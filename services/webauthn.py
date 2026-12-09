"""On-device WebAuthn / Biometric unlock (Face ID, Touch ID, Fingerprint, Windows Hello).

Implements W3C WebAuthn Level 2 registration and authentication with ES256
(ECDSA over NIST P-256 / secp256r1 with SHA-256) using only the Python standard
library — no external cryptographic packages or network services (NFR-05).

Credentials (credential ID, device label, P-256 public key coordinates and sign
counter) are stored as JSON in the local AppSetting table. Private keys never
leave the user's hardware authenticator (Secure Enclave / TPM / Android Keystore).
"""
import base64
import hashlib
import json
import secrets
import struct
from datetime import datetime
from urllib.parse import urlsplit

import database

CREDENTIALS_KEY = 'webauthn_credentials'

# --- NIST P-256 (secp256r1) curve parameters ---------------------------------
_P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
_A = _P - 3
_B = 0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B
_N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
_GX = 0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296
_GY = 0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5
_G = (_GX, _GY)


class WebAuthnError(ValueError):
    """Raised when a WebAuthn registration or assertion fails verification."""


# --- Base64url helpers -------------------------------------------------------

def b64u_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode('ascii')


def b64u_decode(text: str) -> bytes:
    if not isinstance(text, str) or not text:
        raise WebAuthnError('Missing base64url payload.')
    pad = '=' * (-len(text) % 4)
    try:
        return base64.urlsafe_b64decode(text + pad)
    except Exception as exc:
        raise WebAuthnError('Invalid base64url encoding.') from exc


# --- Pure-Python ECDSA P-256 verification ------------------------------------

def _on_curve(point):
    if point is None:
        return False
    x, y = point
    return (0 <= x < _P and 0 <= y < _P
            and (y * y - (x * x * x + _A * x + _B)) % _P == 0)


def _point_add(p1, p2):
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    x1, y1 = p1
    x2, y2 = p2
    if x1 == x2:
        if (y1 + y2) % _P == 0:
            return None
        lam = ((3 * x1 * x1 + _A) * pow(2 * y1, -1, _P)) % _P
    else:
        lam = ((y2 - y1) * pow(x2 - x1, -1, _P)) % _P
    x3 = (lam * lam - x1 - x2) % _P
    y3 = (lam * (x1 - x3) - y1) % _P
    return (x3, y3)


def _scalar_mul(k, point):
    if k % _N == 0 or point is None:
        return None
    result = None
    addend = point
    while k:
        if k & 1:
            result = _point_add(result, addend)
        addend = _point_add(addend, addend)
        k >>= 1
    return result


def parse_spki_p256(spki_bytes: bytes):
    """Extract uncompressed P-256 public key (x, y) from a 91-byte DER SPKI."""
    # Standard X.509 SubjectPublicKeyInfo for id-ecPublicKey + prime256v1 ends
    # with the 65-byte BIT STRING payload: 0x04 || X(32) || Y(32).
    if len(spki_bytes) < 65:
        raise WebAuthnError('Unsupported public key format.')
    uncompressed = spki_bytes[-65:]
    if uncompressed[0] != 0x04:
        raise WebAuthnError('Only uncompressed P-256 (ES256) public keys are supported.')
    x = int.from_bytes(uncompressed[1:33], 'big')
    y = int.from_bytes(uncompressed[33:65], 'big')
    if not _on_curve((x, y)):
        raise WebAuthnError('Public key is not a valid P-256 curve point.')
    return x, y


def parse_der_signature(der: bytes):
    """Parse an ASN.1 DER-encoded ECDSA signature SEQUENCE { INTEGER r, INTEGER s }."""
    if len(der) < 8 or der[0] != 0x30:
        raise WebAuthnError('Malformed DER signature.')
    idx = 2
    if der[1] & 0x80:
        len_bytes = der[1] & 0x7F
        idx = 2 + len_bytes
    if idx >= len(der) or der[idx] != 0x02:
        raise WebAuthnError('Malformed DER signature (r).')
    r_len = der[idx + 1]
    r_start = idx + 2
    r_end = r_start + r_len
    if r_end >= len(der) or der[r_end] != 0x02:
        raise WebAuthnError('Malformed DER signature (s).')
    s_len = der[r_end + 1]
    s_start = r_end + 2
    s_end = s_start + s_len
    if s_end > len(der):
        raise WebAuthnError('Truncated DER signature.')
    r = int.from_bytes(der[r_start:r_end], 'big')
    s = int.from_bytes(der[s_start:s_end], 'big')
    return r, s


def verify_es256(x: int, y: int, message: bytes, der_sig: bytes) -> bool:
    """Verify an ES256 (ECDSA P-256 + SHA-256) DER signature."""
    if not _on_curve((x, y)):
        return False
    try:
        r, s = parse_der_signature(der_sig)
    except WebAuthnError:
        return False
    if not (1 <= r < _N and 1 <= s < _N):
        return False
    z = int.from_bytes(hashlib.sha256(message).digest(), 'big')
    w = pow(s, -1, _N)
    u1 = (z * w) % _N
    u2 = (r * w) % _N
    pt = _point_add(_scalar_mul(u1, _G), _scalar_mul(u2, (x, y)))
    if pt is None:
        return False
    return (pt[0] % _N) == r


# --- Credential storage in AppSetting ----------------------------------------

def list_credentials(conn):
    raw = database.get_setting(conn, CREDENTIALS_KEY)
    if not raw:
        return []
    try:
        items = json.loads(raw)
        return items if isinstance(items, list) else []
    except ValueError:
        return []


def has_credentials(conn) -> bool:
    return bool(list_credentials(conn))


def _save_credentials(conn, items):
    database.set_setting(conn, CREDENTIALS_KEY, json.dumps(items))
    conn.commit()


def remove_credential(conn, credential_id: str) -> bool:
    items = list_credentials(conn)
    kept = [item for item in items if item.get('id') != credential_id]
    if len(kept) == len(items):
        return False
    _save_credentials(conn, kept)
    return True


def new_challenge() -> str:
    return b64u_encode(secrets.token_bytes(32))


def rp_id_from_origin(origin: str) -> str:
    host = urlsplit(origin).hostname or 'localhost'
    return host.lower()


# --- WebAuthn ceremony verification ------------------------------------------

def _check_client_data(client_data_bytes: bytes, expected_type: str,
                       expected_challenge: str, expected_origin: str):
    try:
        client_data = json.loads(client_data_bytes.decode('utf-8'))
    except Exception as exc:
        raise WebAuthnError('Invalid clientDataJSON.') from exc
    if client_data.get('type') != expected_type:
        raise WebAuthnError('Unexpected WebAuthn ceremony type.')
    if not secrets.compare_digest(str(client_data.get('challenge', '')),
                                  expected_challenge):
        raise WebAuthnError('Challenge mismatch.')
    actual_origin = str(client_data.get('origin', '')).rstrip('/')
    if not secrets.compare_digest(actual_origin, expected_origin.rstrip('/')):
        raise WebAuthnError('Origin mismatch.')


def verify_and_register(conn, payload: dict, expected_challenge: str,
                        expected_origin: str, label: str = 'This device'):
    """Verify a WebAuthn registration response and persist the public key."""
    cred_id = str(payload.get('id') or '').strip()
    if not cred_id:
        raise WebAuthnError('Missing credential ID.')
    client_data_bytes = b64u_decode(payload.get('clientDataJSON'))
    spki_bytes = b64u_decode(payload.get('publicKeySpki'))

    _check_client_data(client_data_bytes, 'webauthn.create',
                       expected_challenge, expected_origin)
    x, y = parse_spki_p256(spki_bytes)

    items = [item for item in list_credentials(conn) if item.get('id') != cred_id]
    clean_label = ' '.join((label or 'This device').split())[:48] or 'This device'
    record = {
        'id': cred_id,
        'label': clean_label,
        'x': f'{x:064x}',
        'y': f'{y:064x}',
        'sign_count': 0,
        'created_at': datetime.now().strftime('%d %b %Y'),
    }
    items.append(record)
    _save_credentials(conn, items)
    return record


def verify_assertion(conn, payload: dict, expected_challenge: str,
                     expected_origin: str):
    """Verify a WebAuthn assertion (biometric unlock) against stored public keys."""
    cred_id = str(payload.get('id') or '').strip()
    items = list_credentials(conn)
    match = next((item for item in items if item.get('id') == cred_id), None)
    if not match:
        raise WebAuthnError('Unknown biometric credential.')

    client_data_bytes = b64u_decode(payload.get('clientDataJSON'))
    auth_data = b64u_decode(payload.get('authenticatorData'))
    signature = b64u_decode(payload.get('signature'))

    _check_client_data(client_data_bytes, 'webauthn.get',
                       expected_challenge, expected_origin)

    if len(auth_data) < 37:
        raise WebAuthnError('Truncated authenticatorData.')
    rp_id = rp_id_from_origin(expected_origin)
    expected_rp_hash = hashlib.sha256(rp_id.encode('utf-8')).digest()
    if not secrets.compare_digest(auth_data[:32], expected_rp_hash):
        raise WebAuthnError('RP ID hash mismatch.')

    flags = auth_data[32]
    # Bit 0 = User Present (UP), Bit 2 = User Verified (UV, e.g. biometric/PIN)
    if not (flags & 0x01) or not (flags & 0x04):
        raise WebAuthnError('Biometric user verification was not confirmed.')

    sign_count = struct.unpack('>I', auth_data[33:37])[0]
    stored_count = int(match.get('sign_count') or 0)
    if sign_count != 0 and stored_count != 0 and sign_count <= stored_count:
        raise WebAuthnError('Authenticator sign counter did not advance.')

    signed_payload = auth_data + hashlib.sha256(client_data_bytes).digest()
    x = int(match['x'], 16)
    y = int(match['y'], 16)
    if not verify_es256(x, y, signed_payload, signature):
        raise WebAuthnError('Biometric signature verification failed.')

    match['sign_count'] = sign_count
    match['last_used'] = datetime.now().strftime('%d %b %Y')
    _save_credentials(conn, items)
    return match
