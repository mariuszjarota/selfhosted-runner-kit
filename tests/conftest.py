# Copyright (C) 2026 Mariusz Jarota
# SPDX-License-Identifier: GPL-2.0
"""Test environment: app.config reads the environment at import time and app.main opens its
database at import time, so safe defaults must exist before any test module imports them."""
import os
import tempfile

from cryptography.fernet import Fernet

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="skr-tests-"))
os.environ.setdefault("SESSION_SECRET", "s" * 48)
os.environ.setdefault("MASTER_PASSWORD_HASH", "$argon2id$placeholder")
os.environ.setdefault("TOKEN_ENCRYPTION_KEY", Fernet.generate_key().decode())
