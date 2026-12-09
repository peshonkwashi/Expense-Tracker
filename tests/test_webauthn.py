"""Unit tests for on-device WebAuthn / Biometric unlock (services/webauthn.py + routes)."""
import hashlib
import json
import os
import secrets
import struct
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402
from services import webauthn  # noqa: E402


def _der_int(value: int) -> bytes:
    raw = value.to_bytes((value.bit_length() + 7) // 8 or 1, 'big')
    if raw[0] & 0x80:
        raw = b'\x00' + raw
    return bytes([0x02, len(raw)]) + raw


def _sign_es256(priv_key: int, message: bytes) -> bytes:
    """Pure-Python ECDSA P-256 signer for deterministic test vectors."""
    z = int.from_bytes(hashlib.sha256(message).digest(), 'big')
    while True:
        k = secrets.randbelow(webauthn._N - 1) + 1
        pt = webauthn._scalar_mul(k, webauthn._G)
        r = pt[0] % webauthn._N
        if r == 0:
            continue
        s = (pow(k, -1, webauthn._N) * (z + r * priv_key)) % webauthn._N
        if s == 0:
            continue
        body = _der_int(r) + _der_int(s)
        return bytes([0x30, len(body)]) + body


def _make_keypair():
    priv = secrets.randbelow(webauthn._N - 1) + 1
    x, y = webauthn._scalar_mul(priv, webauthn._G)
    # 26-byte SPKI header + 65-byte uncompressed point (0x04 || x || y)
    spki_prefix = bytes.fromhex(
        '3059301306072a8648ce3d020106082a8648ce3d030107034200')
    spki = spki_prefix + b'\x04' + x.to_bytes(32, 'big') + y.to_bytes(32, 'big')
    return priv, (x, y), spki


class BiometricUnlockTests(unittest.TestCase):
    def setUp(self):
        handle = tempfile.NamedTemporaryFile(suffix='.db', delete=False)
        handle.close()
        self.db_path = handle.name
        self.model_dir = tempfile.mkdtemp()
        self._original = (config.DATABASE_PATH, config.CATEGORISER_PATH)
        config.DATABASE_PATH = self.db_path
        config.CATEGORISER_PATH = os.path.join(self.model_dir, 'categoriser.joblib')

        import database
        import security
        database.init_db()
        security.reset_login_attempts()

        import app as app_module
        app_module.app.config['TESTING'] = True
        app_module.app.config['WTF_CSRF_ENABLED'] = False
        self.client = app_module.app.test_client()

        self.client.post('/setup', data={
            'full_name': 'Test User', 'salary_amount': '12000',
            'salary_day': '25', 'password': 'test-password-123',
            'password_confirm': 'test-password-123', 'accept_notice': '1',
        }, follow_redirects=True)

    def tearDown(self):
        config.DATABASE_PATH, config.CATEGORISER_PATH = self._original
        if os.path.exists(self.db_path):
            try:
                os.unlink(self.db_path)
            except OSError:
                pass
        try:
            os.rmdir(self.model_dir)
        except OSError:
            pass

    def _enroll_device(self):
        priv, _, spki = _make_keypair()
        opts_res = self.client.post('/settings/biometrics/options',
                                    json={'password': 'test-password-123'})
        self.assertEqual(opts_res.status_code, 200)
        opts = opts_res.get_json()
        cred_id = webauthn.b64u_encode(secrets.token_bytes(16))
        client_data = json.dumps({
            'type': 'webauthn.create',
            'challenge': opts['challenge'],
            'origin': 'http://localhost',
        }).encode('utf-8')
        reg_res = self.client.post('/settings/biometrics/register', json={
            'id': cred_id,
            'clientDataJSON': webauthn.b64u_encode(client_data),
            'publicKeySpki': webauthn.b64u_encode(spki),
            'label': 'Test Fingerprint',
        })
        self.assertEqual(reg_res.status_code, 200)
        return priv, cred_id

    def test_enroll_and_unlock_with_valid_es256_biometric_signature(self):
        priv, cred_id = self._enroll_device()

        # Settings shows the enrolled device.
        settings_html = self.client.get('/settings').data
        self.assertIn(b'Test Fingerprint', settings_html)

        # Sign out; /login now renders the biometric unlock button.
        self.client.post('/logout')
        login_html = self.client.get('/login').data
        self.assertIn(b'id="biometric-login-btn"', login_html)

        # Request a biometric login challenge.
        opt_res = self.client.post('/login/biometric/options', json={})
        self.assertEqual(opt_res.status_code, 200)
        opts = opt_res.get_json()
        self.assertIn(cred_id, opts['allowCredentials'])

        # Sign authenticatorData || SHA256(clientDataJSON) with the private key.
        rp_hash = hashlib.sha256(b'localhost').digest()
        auth_data = rp_hash + bytes([0x05]) + struct.pack('>I', 1)  # UP + UV flags
        client_data = json.dumps({
            'type': 'webauthn.get',
            'challenge': opts['challenge'],
            'origin': 'http://localhost',
        }).encode('utf-8')
        sig = _sign_es256(priv, auth_data + hashlib.sha256(client_data).digest())

        verify_res = self.client.post('/login/biometric/verify', json={
            'id': cred_id,
            'clientDataJSON': webauthn.b64u_encode(client_data),
            'authenticatorData': webauthn.b64u_encode(auth_data),
            'signature': webauthn.b64u_encode(sig),
        })
        self.assertEqual(verify_res.status_code, 200)
        self.assertTrue(verify_res.get_json()['ok'])

        # Authenticated session now unlocks the dashboard.
        dash = self.client.get('/')
        self.assertEqual(dash.status_code, 200)
        self.assertIn(b'Hello, Test', dash.data)

    def test_tampered_signature_is_rejected_and_device_can_be_removed(self):
        priv, cred_id = self._enroll_device()
        self.client.post('/logout')

        opts = self.client.post('/login/biometric/options', json={}).get_json()
        rp_hash = hashlib.sha256(b'localhost').digest()
        auth_data = rp_hash + bytes([0x05]) + struct.pack('>I', 1)
        client_data = json.dumps({
            'type': 'webauthn.get',
            'challenge': opts['challenge'],
            'origin': 'http://localhost',
        }).encode('utf-8')
        # Sign the wrong payload so the signature must fail.
        bad_sig = _sign_es256(priv, b'wrong-message')

        res = self.client.post('/login/biometric/verify', json={
            'id': cred_id,
            'clientDataJSON': webauthn.b64u_encode(client_data),
            'authenticatorData': webauthn.b64u_encode(auth_data),
            'signature': webauthn.b64u_encode(bad_sig),
        })
        self.assertEqual(res.status_code, 401)
        # Still locked out of dashboard.
        self.assertEqual(self.client.get('/', follow_redirects=False).status_code, 302)

        # Sign back in with password and remove the biometric device.
        self.client.post('/login', data={'password': 'test-password-123'})
        removed = self.client.post('/settings/biometrics/remove',
                                   data={'credential_id': cred_id},
                                   follow_redirects=True)
        self.assertIn(b'Biometric device removed.', removed.data)

    # --- polish (2026-11-25) --------------------------------------------------

    def _assertion(self, priv, cred_id, challenge, flags=0x05, counter=1):
        auth_data = (hashlib.sha256(b'localhost').digest() + bytes([flags])
                     + struct.pack('>I', counter))
        client_data = json.dumps({'type': 'webauthn.get', 'challenge': challenge,
                                  'origin': 'http://localhost'}).encode('utf-8')
        sig = _sign_es256(priv, auth_data + hashlib.sha256(client_data).digest())
        return {'id': cred_id, 'clientDataJSON': webauthn.b64u_encode(client_data),
                'authenticatorData': webauthn.b64u_encode(auth_data),
                'signature': webauthn.b64u_encode(sig)}

    def test_enrolling_requires_the_current_password(self):
        # An unlocked session alone must not be enough to add a way in that
        # skips the password.
        missing = self.client.post('/settings/biometrics/options', json={})
        self.assertEqual(missing.status_code, 403)
        wrong = self.client.post('/settings/biometrics/options',
                                 json={'password': 'not-my-password'})
        self.assertEqual(wrong.status_code, 403)
        self.assertIn('password is incorrect', wrong.get_json()['error'])
        # No challenge was issued, so registration can't proceed either.
        _, _, spki = _make_keypair()
        reg = self.client.post('/settings/biometrics/register', json={
            'id': 'abc', 'clientDataJSON': 'e30', 'publicKeySpki': webauthn.b64u_encode(spki)})
        self.assertEqual(reg.status_code, 400)

    def test_a_login_challenge_cannot_be_replayed(self):
        priv, cred_id = self._enroll_device()
        self.client.post('/logout')
        challenge = self.client.post('/login/biometric/options', json={}).get_json()['challenge']
        signed = self._assertion(priv, cred_id, challenge)
        self.assertEqual(self.client.post('/login/biometric/verify', json=signed).status_code, 200)
        self.client.post('/logout')
        # The same signed response, sent again, must not sign anyone in.
        replay = self.client.post('/login/biometric/verify', json=signed)
        self.assertEqual(replay.status_code, 400)
        self.assertEqual(self.client.get('/', follow_redirects=False).status_code, 302)

    def test_presence_without_biometric_verification_is_rejected(self):
        # UP set but UV clear: the device was touched but the face/finger/PIN
        # was never checked. That must not unlock the app.
        priv, cred_id = self._enroll_device()
        self.client.post('/logout')
        challenge = self.client.post('/login/biometric/options', json={}).get_json()['challenge']
        res = self.client.post('/login/biometric/verify',
                               json=self._assertion(priv, cred_id, challenge, flags=0x01))
        self.assertEqual(res.status_code, 401)

    def test_failures_are_explained_in_plain_language(self):
        priv, cred_id = self._enroll_device()
        self.client.post('/logout')
        challenge = self.client.post('/login/biometric/options', json={}).get_json()['challenge']
        bad = self._assertion(priv, cred_id, challenge)
        bad['signature'] = webauthn.b64u_encode(_sign_es256(priv, b'tampered'))
        error = self.client.post('/login/biometric/verify', json=bad).get_json()['error']
        self.assertEqual(error, "Biometric unlock didn't work this time. Unlock with "
                                "your password instead.")
        challenge = self.client.post('/login/biometric/options', json={}).get_json()['challenge']
        gone = self._assertion(priv, 'no-such-device', challenge)
        error = self.client.post('/login/biometric/verify', json=gone).get_json()['error']
        self.assertIn('was removed', error)

    def test_login_page_leads_with_biometrics_without_stealing_focus(self):
        self._enroll_device()
        self.client.post('/logout')
        html = self.client.get('/login').data
        self.assertIn(b'id="biometric-login-block"', html)
        self.assertNotIn(b'autofocus', html)  # keyboard mustn't cover the button
        # Without an enrolled device the password field keeps its autofocus.
        self.client.post('/login', data={'password': 'test-password-123'})
        cred = webauthn.list_credentials(__import__('database').get_db_connection())[0]['id']
        self.client.post('/settings/biometrics/remove', data={'credential_id': cred})
        self.client.post('/logout')
        self.assertIn(b'autofocus', self.client.get('/login').data)

    # --- Attacks on the sign-in ceremony itself ---

    def _assert(self, priv, cred_id, origin='http://localhost', rp=b'localhost', counter=1):
        self.client.post('/logout')
        opts = self.client.post('/login/biometric/options', json={}).get_json()
        auth_data = hashlib.sha256(rp).digest() + bytes([0x05]) + struct.pack('>I', counter)
        client_data = json.dumps({'type': 'webauthn.get', 'challenge': opts['challenge'],
                                  'origin': origin}).encode('utf-8')
        sig = _sign_es256(priv, auth_data + hashlib.sha256(client_data).digest())
        return self.client.post('/login/biometric/verify', json={
            'id': cred_id,
            'clientDataJSON': webauthn.b64u_encode(client_data),
            'authenticatorData': webauthn.b64u_encode(auth_data),
            'signature': webauthn.b64u_encode(sig),
        })

    def test_a_signature_made_for_another_site_is_rejected(self):
        priv, cred_id = self._enroll_device()
        self.assertEqual(self._assert(priv, cred_id, origin='https://evil.example').status_code, 401)
        self.assertEqual(self._assert(priv, cred_id, rp=b'evil.example').status_code, 401)
        self.assertEqual(self.client.get('/').status_code, 302)   # still signed out

    def test_a_counter_that_goes_backwards_is_rejected(self):
        # A cloned authenticator replays an old counter value.
        priv, cred_id = self._enroll_device()
        self.assertEqual(self._assert(priv, cred_id, counter=5).status_code, 200)
        self.assertEqual(self._assert(priv, cred_id, counter=5).status_code, 401)
        self.assertEqual(self._assert(priv, cred_id, counter=6).status_code, 200)


class IndependentEcdsaVectorTests(unittest.TestCase):
    """The verifier against published reference signatures (RFC 6979, A.2.5:
    P-256 with SHA-256). The tests above sign with this module's own curve
    arithmetic, so a fault shared by signer and verifier would pass them;
    these vectors come from outside the code."""

    PRIV = 0xC9AFA9D845BA75166B5C215767B1D6934E50C3DB36E89B127B8A622B120F6721
    UX = 0x60FED4BA255A9D31C961EB74C6356D68C049B8923B61FA6CE669622E60F29FB6
    UY = 0x7903FE1008B8BC99A41AE9E95628BC64F2F1B20C2D7E9F5177A3C294D4462299
    VECTORS = {
        b'sample': (0xEFD48B2AACB6A8FD1140DD9CD45E81D69D2C877B56AAF991C34D0EA84EAF3716,
                    0xF7CB1C942D657C41D436C7A1B6E29F65F3E900DBB9AFF4064DC4AB2F843ACDA8),
        b'test': (0xF1ABB023518351CD71D881567B1EA663ED3EFCF6C5132B354F28D3B0B7D38367,
                  0x019F4113742A2B14BD25926B49C649155F267E60D3814B4C0CC84250E46F0083),
    }

    @staticmethod
    def _der(r, s):
        body = _der_int(r) + _der_int(s)
        return bytes([0x30, len(body)]) + body

    def test_public_key_matches_the_published_private_key(self):
        self.assertEqual(webauthn._scalar_mul(self.PRIV, webauthn._G), (self.UX, self.UY))

    def test_published_signatures_verify_and_altered_ones_do_not(self):
        for message, (r, s) in self.VECTORS.items():
            with self.subTest(message=message):
                self.assertTrue(webauthn.verify_es256(self.UX, self.UY, message,
                                                      self._der(r, s)))
                self.assertFalse(webauthn.verify_es256(self.UX, self.UY, message + b'!',
                                                       self._der(r, s)))
                self.assertFalse(webauthn.verify_es256(self.UX, self.UY, message,
                                                       self._der(r, (s + 1) % webauthn._N)))


if __name__ == '__main__':
    unittest.main()
