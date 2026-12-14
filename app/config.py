# Copyright (C) 2026 Mariusz Jarota
# SPDX-License-Identifier: GPL-2.0
import os
import re
from dataclasses import dataclass
from pathlib import Path
from cryptography.fernet import Fernet

UPDATE_POLICIES = ("manual", "notify", "automatic")
RUNNER_IMAGE_PULL_POLICIES = ("if-missing", "always")
UPDATE_INTERVAL_RANGE = (1, 720)
REPOSITORY_PATTERN = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


@dataclass(frozen=True)
class Settings:
    data_dir: Path = Path(os.getenv("DATA_DIR", "/data"))
    master_password_hash: str = os.getenv("MASTER_PASSWORD_HASH", "")
    session_secret: str = os.getenv("SESSION_SECRET", "")
    token_encryption_key: str = os.getenv("TOKEN_ENCRYPTION_KEY", "")
    cookie_secure: bool = os.getenv("COOKIE_SECURE", "false").lower() == "true"
    session_ttl_hours: int = int(os.getenv("SESSION_TTL_HOURS", "12"))
    default_ttl_hours: int = int(os.getenv("DEFAULT_TTL_HOURS", "24"))
    max_ttl_hours: int = int(os.getenv("MAX_TTL_HOURS", "720"))
    max_runners: int = int(os.getenv("MAX_RUNNERS", "1"))
    runner_image: str = os.getenv("RUNNER_IMAGE", "myoung34/github-runner:latest")
    runner_image_pull_policy: str = os.getenv("RUNNER_IMAGE_PULL_POLICY", "if-missing").strip().lower()
    runner_memory_limit: str = os.getenv("RUNNER_MEMORY_LIMIT", "512m")
    runner_cpus: float = float(os.getenv("RUNNER_CPUS", "0.75"))
    runner_pids_limit: int = int(os.getenv("RUNNER_PIDS_LIMIT", "256"))
    scheduler_interval: int = int(os.getenv("SCHEDULER_INTERVAL_SECONDS", "60"))
    expiry_warning_hours: int = int(os.getenv("EXPIRY_WARNING_HOURS", "2"))
    health_failure_threshold: int = int(os.getenv("HEALTH_FAILURE_THRESHOLD", "3"))
    host_memory_warning_percent: int = int(os.getenv("HOST_MEMORY_WARNING_PERCENT", "90"))
    host_disk_warning_percent: int = int(os.getenv("HOST_DISK_WARNING_PERCENT", "90"))
    smtp_host: str = os.getenv("SMTP_HOST", "")
    smtp_port: int = int(os.getenv("SMTP_PORT", "587"))
    smtp_username: str = os.getenv("SMTP_USERNAME", "")
    smtp_password: str = os.getenv("SMTP_PASSWORD", "")
    smtp_starttls: bool = os.getenv("SMTP_STARTTLS", "true").lower() == "true"
    smtp_from: str = os.getenv("SMTP_FROM", "")
    smtp_to: str = os.getenv("SMTP_TO", "")
    issues_enabled: bool = os.getenv("GITHUB_ISSUES_ENABLED", "false").lower() == "true"
    issues_repository: str = os.getenv("GITHUB_ISSUES_REPOSITORY", "")
    issues_token: str = os.getenv("GITHUB_ISSUES_TOKEN", "")
    github_api_url: str = os.getenv("GITHUB_API_URL", "https://api.github.com").rstrip("/")
    update_repository: str = os.getenv("UPDATE_REPOSITORY", "mariuszjarota/selfhosted-runner-kit").strip()
    update_policy: str = os.getenv("UPDATE_POLICY", "manual").strip().lower()
    update_check_interval_hours: int = int(os.getenv("UPDATE_CHECK_INTERVAL_HOURS", "24"))
    log_level: str = os.getenv("LOG_LEVEL", "INFO")


settings = Settings()


def validate_settings() -> None:
    if len(settings.session_secret) < 32:
        raise RuntimeError("SESSION_SECRET must contain at least 32 characters.")
    if not settings.master_password_hash.startswith("$argon2"):
        raise RuntimeError("MASTER_PASSWORD_HASH must be a valid Argon2 hash.")
    try:
        Fernet(settings.token_encryption_key.encode("ascii"))
    except Exception as exc:
        raise RuntimeError("TOKEN_ENCRYPTION_KEY must be a valid Fernet key.") from exc
    if settings.max_runners < 1 or settings.max_ttl_hours < 1:
        raise RuntimeError("MAX_RUNNERS and MAX_TTL_HOURS must be positive.")
    if settings.update_policy not in UPDATE_POLICIES:
        raise RuntimeError("UPDATE_POLICY must be one of: " + ", ".join(UPDATE_POLICIES) + ".")
    low, high = UPDATE_INTERVAL_RANGE
    if not low <= settings.update_check_interval_hours <= high:
        raise RuntimeError(f"UPDATE_CHECK_INTERVAL_HOURS must be between {low} and {high}.")
    if not REPOSITORY_PATTERN.fullmatch(settings.update_repository):
        raise RuntimeError("UPDATE_REPOSITORY must use the OWNER/REPOSITORY format.")
    if settings.runner_image_pull_policy not in RUNNER_IMAGE_PULL_POLICIES:
        raise RuntimeError("RUNNER_IMAGE_PULL_POLICY must be one of: " + ", ".join(RUNNER_IMAGE_PULL_POLICIES) + ".")
    settings.data_dir.mkdir(parents=True, exist_ok=True)
