"""Match emailed receipts to transactions, and add the ones the bank hasn't
shown yet.

Two passes share one mailbox session:

1. Itemise existing transactions (find_receipt_for). For each un-itemised
   transaction from a merchant that emails receipts, the inbox is searched for
   emails from (or mentioning) that merchant within a few days of the
   transaction date. The receipt whose total equals the transaction amount
   wins. If nothing matches exactly and the window held only one receipt, that
   one is used and flagged for review, because a tip or a rounding difference
   can make an honest receipt differ slightly from the bank amount. With
   several receipts and no exact match, nothing is guessed.

2. Add new transactions (read_new_receipts + add_receipts). Recent receipt
   emails not used in pass 1 are read. A receipt that matches an existing
   debit (same amount within 3 days) only itemises it; anything else becomes
   a new transaction. Each new row is keyed by the email's Message-ID, so a
   rescan never adds it twice, and when the bank statement arrives later the
   import merges the bank row into it (services/ingestion.py) instead of
   adding a duplicate.
"""
import hashlib
import os
import re
from dataclasses import dataclass, field
from datetime import date, timedelta

import database
from ml import categorization
from services import fx, imap_fetcher
from services.ocr import (EMAIL_RECEIPT_MERCHANTS, ReceiptScan, ReceiptScanError,
                          build_scan, parse_receipt_text, parse_receipt_total)

MATCH_WINDOW_DAYS = 3
EMAIL_HASH_PREFIX = 'email-'
# Converted from another currency: matched within fx.FX_TOLERANCE, not to the cent.
EMAIL_FX_HASH_PREFIX = 'email-fx-'

MATCHED = 'matched'          # receipt total equals the transaction amount
SOLE_CANDIDATE = 'sole'      # the only receipt nearby, but the total differs
AMBIGUOUS = 'ambiguous'      # several receipts nearby, none matches the amount
UNREADABLE = 'unreadable'    # emails found, but no priced lines could be read
NOT_FOUND = 'not_found'      # no email from this merchant near that date


@dataclass
class EmailReceiptResult:
    status: str
    scan: ReceiptScan = None
    message_key: str = None

    @property
    def usable(self):
        return self.status in (MATCHED, SOLE_CANDIDATE)


def _scan_text(text):
    scan = build_scan(text)  # adds on-top tax lines so items reach the total
    return scan if scan.items else None


def _read_message(msg, scan_file):
    """Read one email as a receipt: (ReceiptScan or None, the email's text).

    The text is returned even when no items were read, so the caller can still
    tell, for example, that the email announces a free trial.
    """
    texts = imap_fetcher.body_texts(msg)
    for text in texts:
        scan = _scan_text(text)
        if scan:
            return scan, text
    body = '\n'.join(texts)
    path = imap_fetcher.save_attachment(msg)
    if not path:
        return None, body
    try:
        scan = scan_file(path)
    except ReceiptScanError:
        return None, body
    finally:
        try:
            os.remove(path)
        except OSError:
            pass
    return (scan, body) if scan and scan.items else (None, body)


def _read_body(msg):
    """Like _read_message, but the email body only: never OCRs an attachment.

    Used for unknown senders without a receipt-style subject, so checking
    whether a possible receipt is genuine stays cheap.
    """
    texts = imap_fetcher.body_texts(msg)
    for text in texts:
        scan = _scan_text(text)
        if scan:
            return scan, text
    return None, '\n'.join(texts)


def scan_message(msg, scan_file):
    """Read one email as a receipt; returns a ReceiptScan with items, or None."""
    return _read_message(msg, scan_file)[0]


def receipt_amount(scan):
    return scan.total if scan.total is not None else scan.items_total


@dataclass
class Priced:
    """A receipt priced in kwacha. For a converted one, `currency`,
    `original` and `rate` record what it was and the rate used."""
    scan: ReceiptScan
    amount: float
    currency: str = None
    original: float = None
    rate: float = None

    @property
    def converted(self):
        return self.currency is not None


def price_in_local(scan, text, converter):
    """The receipt in kwacha, or None when its currency can't be converted.

    Item prices use the same rate as the total, so the items still add up to
    the transaction.
    """
    amount = round(receipt_amount(scan), 2)
    code = fx.detect_currency(text)
    if code is None:
        return Priced(scan, amount)
    converted = converter.to_local(amount, code) if converter else None
    if converted is None:
        return None
    local, rate = converted
    items = [dict(item, price=round(item['price'] * rate, 2)) for item in scan.items]
    total = round(scan.total * rate, 2) if scan.total is not None else None
    return Priced(ReceiptScan(items=items, total=total), local, code, amount, rate)


# --- Pass 1: itemise existing transactions -----------------------------------

def _relevance(msg, keyword):
    """(from_merchant, receipt_like) for an email the inbox search returned.

    The search matches the merchant anywhere in the body, which is needed for a
    delivery app's receipt that only names the restaurant inside ("Your Glovo
    order" ... "KFC"). But the same search also returns promotions, newsletters
    and ads that merely mention the merchant. `from_merchant`: the merchant is
    in the sender or subject. `receipt_like`: the subject reads like a receipt
    (the same words the inbox sweep uses).
    """
    name, address, subject = imap_fetcher.sender_and_subject(msg)
    from_merchant = keyword in categorization.normalise(f'{name} {address} {subject}')
    subject = (subject or '').lower()
    receipt_like = any(word in subject for word in imap_fetcher.RECEIPT_SUBJECT_WORDS)
    return from_merchant, receipt_like


def find_receipt_for(mail, keyword, transaction_date, amount, scan_file,
                     days_either_side=MATCH_WINDOW_DAYS, converter=None):
    """Find and read the emailed receipt for one transaction.

    A receipt in another currency is converted first and matches within
    fx.FX_TOLERANCE, since the bank converted at its own rate.

    Only plausible receipts count. An email that merely mentions the merchant
    in its body, with no receipt-style subject, is ignored outright: otherwise a
    KFC promotion near the purchase date was reported as "found emails but
    could not read the items". An exact amount match is accepted from the
    merchant or from any receipt-subject email; the looser fallbacks (the only
    receipt nearby, or "unreadable") need a receipt-style subject, so a
    merchant's own promotion with prices in it can't be guessed in either.
    """
    messages = imap_fetcher.find_receipt_messages(
        mail, keyword, transaction_date, days_either_side=days_either_side)
    if not messages:
        return EmailReceiptResult(NOT_FOUND)

    read, unreadable_receipt = [], False
    for msg in messages:
        from_merchant, receipt_like = _relevance(msg, keyword)
        if not (from_merchant or receipt_like):
            continue  # a mention in a newsletter, promotion or ad
        scan, text = _read_message(msg, scan_file)
        if is_unpaid_notice(msg, text):
            continue  # a payment reminder, not the receipt for this purchase
        priced = price_in_local(scan, text, converter) if scan else None
        if priced:
            read.append((priced, msg, receipt_like))
        elif receipt_like:
            unreadable_receipt = True

    for priced, msg, _ in read:
        if abs(priced.amount - amount) <= fx.tolerance(amount, priced.converted):
            return EmailReceiptResult(MATCHED, priced.scan, imap_fetcher.message_key(msg))
    receipts = [(priced, msg) for priced, msg, receipt_like in read if receipt_like]
    if len(receipts) == 1:
        priced, msg = receipts[0]
        return EmailReceiptResult(SOLE_CANDIDATE, priced.scan,
                                  imap_fetcher.message_key(msg))
    if receipts:
        return EmailReceiptResult(AMBIGUOUS)
    if unreadable_receipt:
        return EmailReceiptResult(UNREADABLE)
    return EmailReceiptResult(NOT_FOUND)


# --- Pass 2: receipts the bank hasn't shown yet ------------------------------

@dataclass
class NewReceipt:
    message_key: str
    on: date
    merchant: str
    amount: float          # in kwacha
    scan: ReceiptScan      # item prices in kwacha
    currency: str = None   # set when converted from another currency
    original: float = None
    rate: float = None

    @property
    def converted(self):
        return self.currency is not None

    @property
    def description(self):
        if not self.converted:
            return self.merchant
        return f'{self.merchant} ({self.currency} {self.original:,.2f} at {self.rate:,.2f})'


@dataclass
class SweepResult:
    receipts: list = field(default_factory=list)
    foreign_currency: list = field(default_factory=list)
    unreadable: list = field(default_factory=list)
    free_trials: list = field(default_factory=list)
    # Possible receipts from unknown senders that weren't accepted, as
    # {'domain', 'name'} (one per domain) so the user can choose to trust them.
    skipped_senders: list = field(default_factory=list)


# A trial or a K0.00 sign-up is not spending: it is reported, not stored, so it
# can't skew the budget or the forecasts. The first real charge arrives as an
# ordinary receipt and is picked up then.
_FREE_TRIAL = re.compile(r'\b(free\s+trial|trial)\b', re.IGNORECASE)


# Sender names that don't identify a merchant ("noreply", "Receipts").
_GENERIC_SENDER = re.compile(
    r'^(no-?\s?reply|do-?\s?not-?\s?reply|receipts?|billing|notifications?|'
    r'support|info|team|orders?|payments?|accounts?)$', re.IGNORECASE)

# An order that was never paid: reminders and abandoned-checkout nudges quote
# the order total but are not spending ("Forgot something? ... We haven't
# received a payment").
_NOT_PAID = re.compile(
    r"\b(haven'?t|have\s+not|has\s+not|hasn'?t)\s+(yet\s+)?received\s+(a\s+|your\s+|the\s+)?payment"
    r"|\bawaiting\s+(your\s+)?payment|\bpayment\s+(is\s+)?(pending|failed|declined|unsuccessful)"
    r"|\bpending\s+payment|\bcomplete\s+(your\s+)?(purchase|payment|order)"
    r"|\bforgot\s+something|\bstill\s+in\s+your\s+(cart|basket)|\bunpaid\b",
    re.IGNORECASE)


def is_unpaid_notice(msg, text=''):
    """True for a payment reminder / unpaid-order email, which is not a purchase."""
    subject = imap_fetcher.sender_and_subject(msg)[2] or ''
    return bool(_NOT_PAID.search(f'{subject}\n{text or ""}'))


def merchant_of(msg):
    """(merchant keyword, display name) for a receipt email, or (None, None).

    The sender's name and address and the subject are checked against the
    merchants known to email receipts, so a newsletter from an unknown sender
    is never turned into a transaction.

    The display name prefers the actual sender. A known keyword can come from
    the payment method in the subject ("Carry1st Purchase ... via Airtel Money
    Zambia"); naming the purchase after it would file a game purchase as Airtel
    airtime, so a specific sender name ("Carry1st") wins over the keyword.
    """
    name, address, subject = imap_fetcher.sender_and_subject(msg)
    haystack = categorization.normalise(f'{name} {address} {subject}')
    found = [kw for kw in EMAIL_RECEIPT_MERCHANTS if kw in haystack]
    if not found:
        return None, None
    keyword = max(found, key=len)  # 'uber eats' over 'uber'
    if keyword in categorization.normalise(name):
        display = name
    elif name and not _GENERIC_SENDER.match(name.strip()):
        display = name  # the merchant itself sent it; the keyword is incidental
    else:
        display = keyword.title()
    return keyword, display[:60]


# Subjects that state outright that the email is a receipt or invoice.
_STRONG_RECEIPT_SUBJECT = re.compile(
    r'\b(receipt|invoice)\b|\b(order|payment)\s+confirm', re.IGNORECASE)
# "Your receipt from Anthropic, PBC #2653-5179-7080" -> "Anthropic, PBC"
_RECEIPT_FROM = re.compile(r'\bfrom\s+(.+?)\s*(?:#|$)', re.IGNORECASE)

# Wording that says the payment went through, in the subject OR the body:
# "Your payment of ZK475.00 is processed successfully" (Carry1st), "Amount
# paid", "Thank you for your order", "Order confirmed", "Purchased on".
_PAID_SIGNAL = re.compile(
    r'\bpayment\s+(?:was\s+|has\s+been\s+|is\s+)?(?:successful|received|confirmed|complete[d]?|processed)'
    r'|\bprocessed\s+successfully|\bpaid\s+successfully|\bamount\s+paid|\bpaid\s+on\b'
    r'|\bthank(?:s|\s+you)\s+for\s+(?:your\s+)?(?:order|purchase|payment)'
    r'|\border\s+(?:is\s+|has\s+been\s+)?confirmed|\border\s+confirmation|\bpurchased\s+on\b'
    r'|\b(?:receipt|invoice)\b',
    re.IGNORECASE)


def _display_name(msg):
    """Best merchant name for an email: sender name, else the subject's
    "...receipt from <Merchant>", else the address."""
    name, address, subject = imap_fetcher.sender_and_subject(msg)
    if name and not _GENERIC_SENDER.match(name.strip()):
        return name[:60]
    # An unquoted "Anthropic, PBC <...>" From header loses its name.
    from_subject = _RECEIPT_FROM.search(subject or '')
    if from_subject:
        return from_subject.group(1).strip(' ,.-')[:60]
    return (name or imap_fetcher.sender_domain(address) or address)[:60]


def _reconciles(scan):
    """Items that add up exactly to a printed total."""
    return bool(scan and scan.items and scan.total is not None
                and abs(scan.items_total - scan.total) <= 0.01)


def unlisted_merchant_receipt(msg, scan, text=''):
    """Display name for a receipt from a merchant not on the known list, or None.

    A fixed merchant list can't know every shop ("Your receipt from Anthropic,
    PBC" via Stripe; Carry1st's "Your payment of ZK475.00 is processed
    successfully"). Such an email is accepted when it reads as a completed
    purchase: its items add up exactly to the printed total AND something says
    it was paid: a receipt/invoice/confirmation subject, payment wording in
    the subject or body, or Gmail having filed it under Purchases. A newsletter
    or promotion has no reconciled total; an unpaid reminder is rejected before
    this is reached.
    """
    if not _reconciles(scan):
        return None
    subject = imap_fetcher.sender_and_subject(msg)[2] or ''
    if not (_STRONG_RECEIPT_SUBJECT.search(subject)
            or getattr(msg, 'from_purchases_tab', False)
            or _PAID_SIGNAL.search(f'{subject}\n{text or ""}')):
        return None
    return _display_name(msg) or None


# --- Trusted senders (the user's own additions to the merchant list) ---------

TRUSTED_SENDERS_SETTING = 'email_trusted_senders'
SKIPPED_SENDERS_SETTING = 'email_skipped_senders'
_DOMAIN = re.compile(r'^[a-z0-9-]+(\.[a-z0-9-]+)+$')


def _load(conn, key):
    import json
    try:
        value = json.loads(database.get_setting(conn, key) or '[]')
    except ValueError:
        return []
    return [s for s in value if isinstance(s, dict) and _DOMAIN.match(s.get('domain', ''))]


def _save(conn, key, senders):
    import json
    database.set_setting(conn, key, json.dumps(senders))


def trusted_senders(conn):
    """[{'domain', 'name'}] the user chose to always read receipts from."""
    return _load(conn, TRUSTED_SENDERS_SETTING)


def skipped_senders(conn):
    """Possible-receipt senders the last scan skipped, for the user to trust."""
    return _load(conn, SKIPPED_SENDERS_SETTING)


def trust_sender(conn, domain, name=''):
    """Add a sender domain to the trusted list. Returns False if invalid.

    Accepts what people paste as well as a bare domain: an address
    ('receipts@mail.carry1st.com') or a web address ('https://carry1st.com/')
    is reduced to the sender's organisation domain ('carry1st.com').
    """
    domain = _as_domain(domain)
    if not _DOMAIN.match(domain):
        return False
    name = (name or '').strip()[:60] or domain
    senders = [s for s in trusted_senders(conn) if s['domain'] != domain]
    senders.append({'domain': domain, 'name': name})
    _save(conn, TRUSTED_SENDERS_SETTING, sorted(senders, key=lambda s: s['name'].lower()))
    _save(conn, SKIPPED_SENDERS_SETTING,
          [s for s in skipped_senders(conn) if s['domain'] != domain])
    return True


def _as_domain(text):
    text = (text or '').strip().lower()
    text = re.sub(r'^[a-z][a-z0-9+.-]*://', '', text)   # https://
    text = text.split('/', 1)[0].split('?', 1)[0]        # path, query
    if '@' not in text:
        text = 'x@' + text
    return imap_fetcher.sender_domain(text)


def untrust_sender(conn, domain):
    domain = (domain or '').strip().lower()
    _save(conn, TRUSTED_SENDERS_SETTING,
          [s for s in trusted_senders(conn) if s['domain'] != domain])


def remember_skipped(conn, senders):
    """Replace the last scan's skipped-sender list (minus any now trusted)."""
    trusted = {s['domain'] for s in trusted_senders(conn)}
    _save(conn, SKIPPED_SENDERS_SETTING,
          [s for s in senders if s['domain'] not in trusted])


def read_new_receipts(mail, scan_file, skip_keys=(), days_back=30, converter=None,
                      trusted=()):
    """Read the recent receipt emails not already used to itemise something.

    Receipts in another currency are converted to kwacha; one that can't be
    (no rate available) is listed in `foreign_currency` instead of stored.

    Senders are handled in three tiers:
      * on the known-merchant list, or trusted by the user (`trusted`, a list
        of {'domain', 'name'}): read as receipts;
      * anyone else: accepted when the email reads as a completed purchase
        (see unlisted_merchant_receipt);
      * anyone else that looked like it might be a receipt but wasn't accepted
        is reported in `skipped_senders`, so the user can trust that sender.
    """
    trusted = {s['domain']: s.get('name') or s['domain'] for s in (trusted or ())}
    result, skipped = SweepResult(), {}
    for msg in imap_fetcher.find_recent_receipt_messages(mail, days_back=days_back):
        key = imap_fetcher.message_key(msg)
        if key in skip_keys:
            continue
        keyword, merchant = merchant_of(msg)
        subject = imap_fetcher.sender_and_subject(msg)[2] or ''
        domain = imap_fetcher.sender_domain(imap_fetcher.sender_and_subject(msg)[1])
        if not keyword and domain in trusted:
            keyword, merchant = domain, _display_name(msg) or trusted[domain]
        strong = bool(_STRONG_RECEIPT_SUBJECT.search(subject)
                      or getattr(msg, 'from_purchases_tab', False))
        # Attachments are OCR'd only for known/trusted senders or a clearly
        # receipt-like email; anything else is judged on its body (cheap).
        scan, text = (_read_message(msg, scan_file) if (keyword or strong)
                      else _read_body(msg))
        if is_unpaid_notice(msg, text):
            continue  # a reminder for an order that wasn't paid: not spending
        if not keyword:
            merchant = unlisted_merchant_receipt(msg, scan, text)
            if not merchant:
                # A near miss (priced, with a total or payment wording) is
                # reported so the user can trust the sender; a newsletter with
                # no prices is dropped silently.
                if domain and scan and scan.items and (
                        scan.total is not None or _PAID_SIGNAL.search(f'{subject}\n{text}')):
                    skipped.setdefault(domain, {'domain': domain,
                                                'name': _display_name(msg) or domain})
                continue
        priced = price_in_local(scan, text, converter) if scan else None
        if not (priced and priced.amount > 0):
            subject = imap_fetcher.sender_and_subject(msg)[2]
            if _FREE_TRIAL.search(f'{subject}\n{text}'):
                result.free_trials.append(merchant)
            elif scan and priced is None:
                result.foreign_currency.append(merchant)
            else:
                result.unreadable.append(merchant)
            continue
        result.receipts.append(NewReceipt(
            key, imap_fetcher.message_date(msg), merchant, priced.amount,
            priced.scan, priced.currency, priced.original, priced.rate))
    result.skipped_senders = sorted(skipped.values(), key=lambda s: s['name'].lower())
    return result


def email_hash(user_id, message_key, converted=False):
    digest = hashlib.sha256(f'{user_id}|{message_key}'.encode('utf-8')).hexdigest()
    return (EMAIL_FX_HASH_PREFIX if converted else EMAIL_HASH_PREFIX) + digest[:40]


def _insert_items(conn, transaction_id, items):
    for item in items:
        conn.execute(
            'INSERT INTO Receipt_Item (transaction_id, item_name, amount, quantity) '
            'VALUES (?, ?, ?, ?)',
            (transaction_id, item['name'], item['price'], item['quantity']))


def matching_debit(conn, user_id, on, amount, window=MATCH_WINDOW_DAYS,
                   converted=False):
    """The existing debit for this amount closest to `on` (within the window);
    on a tie of dates, the closest amount."""
    return conn.execute(
        "SELECT t.transaction_id, "
        "  EXISTS (SELECT 1 FROM Receipt_Item r WHERE r.transaction_id = t.transaction_id) "
        "    AS has_items "
        "FROM Transaction_Record t "
        "WHERE t.user_id = ? AND t.transaction_type = 'DEBIT' "
        "  AND ABS(t.amount - ?) <= ? AND t.transaction_date BETWEEN ? AND ? "
        "ORDER BY ABS(julianday(t.transaction_date) - julianday(?)), "
        "  ABS(t.amount - ?) LIMIT 1",
        (user_id, amount, fx.tolerance(amount, converted),
         (on - timedelta(days=window)).isoformat(),
         (on + timedelta(days=window)).isoformat(), on.isoformat(), amount)).fetchone()


def add_receipts(conn, user_id, receipts):
    """Store swept receipts. Returns {'added': [...], 'itemised': [...]}.

    Does not commit; the caller commits once for the whole scan (NFR-06).
    """
    added, itemised = [], []
    for receipt in receipts:
        digest = email_hash(user_id, receipt.message_key, receipt.converted)
        if conn.execute('SELECT 1 FROM Transaction_Record WHERE user_id = ? '
                        'AND import_hash = ?', (user_id, digest)).fetchone():
            continue  # added by an earlier scan
        label = f'{receipt.description}: {receipt.amount:,.2f}'

        existing = matching_debit(conn, user_id, receipt.on, receipt.amount,
                                  converted=receipt.converted)
        if existing:
            if not existing['has_items']:
                _insert_items(conn, existing['transaction_id'], receipt.scan.items)
                itemised.append(label)
            continue  # the bank already has it

        on = receipt.on.isoformat()
        category_name, confidence, source = categorization.classify(
            receipt.merchant, receipt.amount, on)
        cursor = conn.execute(
            'INSERT INTO Transaction_Record (transaction_date, description, amount, '
            ' transaction_type, is_salary, category_source, category_confidence, '
            ' import_hash, user_id, category_id) '
            "VALUES (?, ?, ?, 'DEBIT', 0, ?, ?, ?, ?, ?)",
            (on, receipt.description, receipt.amount, source, confidence, digest,
             user_id, database.category_id_for(conn, category_name)))
        _insert_items(conn, cursor.lastrowid, receipt.scan.items)
        added.append(label)
    return {'added': added, 'itemised': itemised}
