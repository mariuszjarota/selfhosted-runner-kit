# Copyright (C) 2026 Mariusz Jarota
# SPDX-License-Identifier: GPL-2.0
import pytest
import pyotp
from cryptography.fernet import Fernet
from app.security import hash_password, verify_password, new_session, valid_session, new_totp_secret, verify_totp, encrypt_secret, decrypt_secret


def test_password_hash_roundtrip():
    encoded = hash_password("a-long-test-password")
    assert encoded.startswith("$argon2")
    assert verify_password("a-long-test-password", encoded)
    assert not verify_password("wrong-password", encoded)


def test_password_minimum_length():
    with pytest.raises(ValueError):
        hash_password("short")


def test_session_signature():
    token = new_session("x" * 48)
    assert valid_session(token, "x" * 48, 60)
    assert not valid_session(token, "y" * 48, 60)
    assert not valid_session("garbage", "x" * 48, 60)


def test_totp():
    secret = new_totp_secret()
    assert verify_totp(secret, pyotp.TOTP(secret).now())


def test_secret_encryption_roundtrip():
    key = Fernet.generate_key().decode()
    encrypted = encrypt_secret("ghp-example-token", key)
    assert encrypted != "ghp-example-token"
    assert decrypt_secret(encrypted, key) == "ghp-example-token"
