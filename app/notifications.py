# Copyright (C) 2026 Mariusz Jarota
# SPDX-License-Identifier: GPL-2.0
import hashlib
import smtplib
from email.message import EmailMessage
import requests
from app.config import settings


def send_email(subject, body):
    if not all((settings.smtp_host, settings.smtp_from, settings.smtp_to)):
        return False
    message = EmailMessage()
    message["Subject"], message["From"], message["To"] = subject, settings.smtp_from, settings.smtp_to
    message.set_content(body)
    with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=15) as smtp:
        smtp.ehlo()
        if settings.smtp_starttls:
            smtp.starttls()
            smtp.ehlo()
        if settings.smtp_username:
            smtp.login(settings.smtp_username, settings.smtp_password)
        smtp.send_message(message)
    return True


def report_issue(title, body, store):
    if not (settings.issues_enabled and settings.issues_repository and settings.issues_token):
        return False
    fingerprint = hashlib.sha256((title + body[:500]).encode()).hexdigest()
    if store.issue_seen(fingerprint):
        return False
    response = requests.post(
        f"{settings.github_api_url}/repos/{settings.issues_repository}/issues",
        headers={"Accept": "application/vnd.github+json", "Authorization": "Bearer " + settings.issues_token,
                 "X-GitHub-Api-Version": "2022-11-28"},
        json={"title": title[:200], "body": body[:6000]}, timeout=20)
    response.raise_for_status()
    return True
