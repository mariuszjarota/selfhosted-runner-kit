# Copyright (C) 2026 Mariusz Jarota
# SPDX-License-Identifier: GPL-2.0
import io
import secrets
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from cryptography.fernet import Fernet, InvalidToken
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
import pyotp
import qrcode

_hasher = PasswordHasher(time_cost=3, memory_cost=65536, parallelism=2)


def hash_password(password: str) -> str:
    if len(password) < 12:
        raise ValueError("Master password must contain at least 12 characters.")
    return _hasher.hash(password)


def verify_password(password: str, encoded: str) -> bool:
    try:
        return _hasher.verify(encoded, password)
    except (VerifyMismatchError, Exception):
        return False


def encrypt_secret(value: str, key: str) -> str:
    return Fernet(key.encode("ascii")).encrypt(value.encode()).decode("ascii")


def decrypt_secret(value: str, key: str) -> str:
    try:
        return Fernet(key.encode("ascii")).decrypt(value.encode("ascii")).decode()
    except InvalidToken as exc:
        raise ValueError("Could not decrypt stored GitHub token; check TOKEN_ENCRYPTION_KEY.") from exc


def new_session(secret: str) -> str:
    return URLSafeTimedSerializer(secret, salt="skr-session").dumps({"auth": "master"})


def valid_session(token: str, secret: str, max_age: int) -> bool:
    try:
        data = URLSafeTimedSerializer(secret, salt="skr-session").loads(token, max_age=max_age)
        return secrets.compare_digest(str(data.get("auth", "")), "master")
    except (BadSignature, SignatureExpired, TypeError, ValueError):
        return False


def new_totp_secret() -> str:
    return pyotp.random_base32()


def verify_totp(secret: str, code: str) -> bool:
    return pyotp.TOTP(secret).verify(code, valid_window=1)


def totp_uri(secret: str) -> str:
    return pyotp.TOTP(secret).provisioning_uri(name="Self-hosted Runner Kit", issuer_name="Self-hosted Runner Kit")


def qr_png(uri: str) -> bytes:
    image = qrcode.make(uri)
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()
