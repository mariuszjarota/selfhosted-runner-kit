# Security and two-factor authentication

## Threat model

The panel has access to the Docker daemon socket. Docker daemon access is effectively host-root access. Run this project on a dedicated, patched host.

- Keep port 8080 bound to loopback.
- Use HTTPS for remote browser access.
- Keep .env readable only by root. It contains the session signing secret and the Fernet key used to encrypt GitHub PATs stored in SQLite. Back up .env and the database together; losing the encryption key makes stored PATs unrecoverable.
- Use a unique master password of at least 12 characters.
- Use narrowly scoped, short-lived GitHub tokens.
- Treat workflow code and third-party actions as untrusted.

## Master password

The installer hashes the master password using Argon2id. The plaintext password is not written to disk. The signed session cookie is HttpOnly, SameSite=Strict and time-limited. COOKIE_SECURE defaults to false for localhost/SSH-tunnel access; set it to true when serving the panel through HTTPS.

To generate a new hash, run this on the server:

~~~bash
cd /opt/selfhosted-runner-kit
sudo docker run --rm --entrypoint python selfhosted-runner-kit:local -c 'import getpass; from argon2 import PasswordHasher; print(PasswordHasher().hash(getpass.getpass()))'
~~~

Replace MASTER_PASSWORD_HASH in .env and recreate the panel. Rotate SESSION_SECRET to invalidate existing sessions. For manual deployments, generate TOKEN_ENCRYPTION_KEY with the following command and save it in .env. Do not regenerate this key after runners have been created, or their stored PATs cannot be decrypted:

~~~bash
python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'
~~~

## Optional TOTP

Sign in, select Set up TOTP, add the displayed secret to an authenticator app, and confirm with a current six-digit code. Store recovery material securely. This release does not provide recovery codes.

If the authenticator is lost, stop the panel, back up the database, and clear the TOTP setting from the trusted server console:

~~~bash
sudo docker compose stop panel
sudo sqlite3 /opt/selfhosted-runner-kit/data/runner-kit.sqlite3 "DELETE FROM settings WHERE key IN ('totp_secret','totp_pending');"
sudo docker compose start panel
~~~

Protect the server console and backup: they are equivalent to administrator access.

## Incident response

If a PAT may have leaked, revoke it immediately in GitHub and inspect runner registrations and workflow runs. If the panel may be compromised, isolate the host, revoke relevant tokens, rotate credentials, rebuild from a trusted release and review host state.
