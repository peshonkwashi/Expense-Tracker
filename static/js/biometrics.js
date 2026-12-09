/* Client-side WebAuthn (Face ID / Touch ID / Fingerprint / Windows Hello).
 *
 * Handles both enrollment on Settings (#biometric-register-btn) and one-tap
 * biometric sign-in on /login (#biometric-login-btn). All cryptographic
 * verification runs locally on the Flask server (services/webauthn.py).
 */
(function () {
    'use strict';

    function b64uToBytes(str) {
        var base64 = str.replace(/-/g, '+').replace(/_/g, '/');
        while (base64.length % 4) base64 += '=';
        var bin = atob(base64);
        var bytes = new Uint8Array(bin.length);
        for (var i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
        return bytes;
    }

    function bytesToB64u(buf) {
        var bytes = new Uint8Array(buf);
        var bin = '';
        for (var i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
        return btoa(bin).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
    }

    function isRawIp(hostname) {
        return /^\d{1,3}(\.\d{1,3}){3}$/.test(hostname) || hostname.indexOf(':') !== -1;
    }

    function detectDeviceLabel() {
        var ua = navigator.userAgent || '';
        if (/iPhone/i.test(ua)) return 'iPhone (Face ID / Touch ID)';
        if (/iPad/i.test(ua)) return 'iPad (Face ID / Touch ID)';
        if (/Android/i.test(ua)) return 'Android phone';
        if (/Windows/i.test(ua)) return 'Windows Hello';
        if (/Macintosh|Mac OS/i.test(ua)) return 'Mac (Touch ID)';
        return 'This device';
    }

    function checkSupport() {
        if (!window.isSecureContext) {
            return Promise.resolve({
                ok: false,
                reason: 'Biometric unlock needs a secure connection (localhost or HTTPS).'
            });
        }
        if (isRawIp(location.hostname)) {
            return Promise.resolve({
                ok: false,
                reason: 'Browsers do not allow biometric passkeys on a raw IP address (' +
                        location.hostname + '). Open the app at localhost (or via USB ' +
                        'port forwarding / an HTTPS hostname) to use biometrics.'
            });
        }
        if (!window.PublicKeyCredential || !navigator.credentials) {
            return Promise.resolve({
                ok: false,
                reason: 'This browser does not support biometric passkeys (WebAuthn).'
            });
        }
        if (typeof PublicKeyCredential.isUserVerifyingPlatformAuthenticatorAvailable !== 'function') {
            return Promise.resolve({ ok: true });
        }
        return PublicKeyCredential.isUserVerifyingPlatformAuthenticatorAvailable()
            .then(function (avail) {
                if (!avail) {
                    return {
                        ok: false,
                        reason: 'No Face ID, Touch ID, fingerprint reader or Windows Hello ' +
                                'authenticator was detected on this device.'
                    };
                }
                return { ok: true };
            })
            .catch(function () { return { ok: true }; });
    }

    function initSettingsEnrollment() {
        var btn = document.getElementById('biometric-register-btn');
        var status = document.getElementById('biometric-status');
        var block = document.getElementById('biometric-enroll');
        var password = document.getElementById('biometric-password');
        if (!btn) return;
        var csrf = btn.getAttribute('data-csrf') || '';

        checkSupport().then(function (sup) {
            if (!sup.ok) {
                if (status) status.textContent = sup.reason;
                return;
            }
            if (block) block.hidden = false;
            btn.hidden = false;
            if (status) {
                status.textContent = 'Use your device\'s Face ID, fingerprint or ' +
                    'Windows Hello to unlock the app without typing your password.';
            }
        });

        btn.addEventListener('click', function () {
            // Enrolling adds a way in that skips the password, so the server
            // asks for the current password first.
            if (password && !password.value) {
                if (status) status.textContent = 'Enter your current password first.';
                password.focus();
                return;
            }
            btn.disabled = true;
            var origText = btn.textContent;
            btn.textContent = 'Waiting for biometric prompt…';
            if (status) status.textContent = '';

            fetch('/settings/biometrics/options', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrf },
                body: JSON.stringify({ password: password ? password.value : '' })
            }).then(function (res) {
                return res.json().then(function (d) {
                    if (!res.ok) throw new Error(d.error || 'Could not start enrollment.');
                    return d;
                });
            }).then(function (opts) {
                var publicKey = {
                    challenge: b64uToBytes(opts.challenge),
                    rp: opts.rp,
                    user: {
                        id: b64uToBytes(opts.user.id),
                        name: opts.user.name,
                        displayName: opts.user.displayName
                    },
                    pubKeyCredParams: [{ type: 'public-key', alg: -7 }],
                    authenticatorSelection: {
                        authenticatorAttachment: 'platform',
                        userVerification: 'required',
                        residentKey: 'preferred'
                    },
                    timeout: 60000,
                    attestation: 'none',
                    excludeCredentials: (opts.excludeCredentials || []).map(function (id) {
                        return { type: 'public-key', id: b64uToBytes(id) };
                    })
                };
                return navigator.credentials.create({ publicKey: publicKey });
            }).then(function (cred) {
                if (!cred || !cred.response || typeof cred.response.getPublicKey !== 'function') {
                    throw new Error('This browser could not export the biometric public key.');
                }
                var spki = cred.response.getPublicKey();
                if (!spki) {
                    throw new Error('Only ES256 biometric keys are supported.');
                }
                return fetch('/settings/biometrics/register', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrf },
                    body: JSON.stringify({
                        id: bytesToB64u(cred.rawId),
                        clientDataJSON: bytesToB64u(cred.response.clientDataJSON),
                        publicKeySpki: bytesToB64u(spki),
                        label: detectDeviceLabel()
                    })
                }).then(function (res) {
                    return res.json().then(function (d) {
                        if (!res.ok) throw new Error(d.error || 'Enrollment failed.');
                        return d;
                    });
                });
            }).then(function () {
                if (password) password.value = '';
                location.reload();
            }).catch(function (err) {
                btn.disabled = false;
                btn.textContent = origText;
                if (status) {
                    status.textContent = friendlyError(err,
                        'Biometric prompt was cancelled.',
                        'Could not enable biometric unlock.');
                }
            });
        });
    }

    /* Browser errors arrive as DOMException names; show them in plain words. */
    function friendlyError(err, cancelled, fallback) {
        var name = err && err.name;
        if (name === 'NotAllowedError' || name === 'AbortError') return cancelled;
        if (name === 'InvalidStateError') {
            return 'This device is already set up for biometric unlock.';
        }
        if (name === 'SecurityError' || name === 'NotSupportedError') {
            return 'This browser blocked biometric unlock on this connection. ' +
                   'Use your password instead.';
        }
        return (err && err.message) || fallback;
    }

    function initBiometricLogin() {
        var btn = document.getElementById('biometric-login-btn');
        var status = document.getElementById('biometric-login-status');
        if (!btn) return;
        var csrf = btn.getAttribute('data-csrf') || '';
        var nextUrl = btn.getAttribute('data-next') || '';
        var block = document.getElementById('biometric-login-block');

        checkSupport().then(function (sup) {
            if (sup.ok) {
                if (block) block.hidden = false;
                btn.hidden = false;
            } else {
                // No biometrics here: hand the focus straight to the password.
                var pwd = document.getElementById('password');
                if (pwd) pwd.focus();
            }
        });

        btn.addEventListener('click', function () {
            btn.disabled = true;
            var origText = btn.textContent;
            btn.textContent = 'Verifying…';
            if (status) { status.hidden = true; status.textContent = ''; }

            fetch('/login/biometric/options', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrf },
                body: JSON.stringify({})
            }).then(function (res) {
                return res.json().then(function (d) {
                    if (!res.ok) throw new Error(d.error || 'Biometric unlock unavailable.');
                    return d;
                });
            }).then(function (opts) {
                var publicKey = {
                    challenge: b64uToBytes(opts.challenge),
                    rpId: opts.rpId,
                    userVerification: 'required',
                    timeout: 60000,
                    allowCredentials: (opts.allowCredentials || []).map(function (id) {
                        return { type: 'public-key', id: b64uToBytes(id) };
                    })
                };
                return navigator.credentials.get({ publicKey: publicKey });
            }).then(function (assertion) {
                return fetch('/login/biometric/verify', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrf },
                    body: JSON.stringify({
                        id: bytesToB64u(assertion.rawId),
                        clientDataJSON: bytesToB64u(assertion.response.clientDataJSON),
                        authenticatorData: bytesToB64u(assertion.response.authenticatorData),
                        signature: bytesToB64u(assertion.response.signature),
                        next: nextUrl
                    })
                }).then(function (res) {
                    return res.json().then(function (d) {
                        if (!res.ok) throw new Error(d.error || 'Biometric verification failed.');
                        return d;
                    });
                });
            }).then(function (data) {
                location.assign(data.redirect || '/');
            }).catch(function (err) {
                btn.disabled = false;
                btn.textContent = origText;
                if (status) {
                    status.hidden = false;
                    status.textContent = friendlyError(err,
                        'Biometric prompt was cancelled. You can still unlock with your password.',
                        'Biometric unlock failed. Use your password instead.');
                }
            });
        });
    }

    function init() {
        initSettingsEnrollment();
        initBiometricLogin();
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }
})();
