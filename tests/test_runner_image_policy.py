# Copyright (C) 2026 Mariusz Jarota
# SPDX-License-Identifier: GPL-2.0
from dataclasses import replace

import pytest
from docker.errors import APIError, ImageNotFound

import app.manager as manager_module
from app.manager import RunnerManager
from app.store import Store


class Images:
    def __init__(self, present=True, pull_error=None):
        self.present, self.pull_error, self.pulled = present, pull_error, []

    def get(self, name):
        if not self.present:
            raise ImageNotFound("missing")
        return object()

    def pull(self, name):
        if self.pull_error:
            raise self.pull_error
        self.pulled.append(name)
        self.present = True


class Container:
    id = "container-1"

    def remove(self, **kwargs):
        pass


class Containers:
    """Records every use; the image policy itself must never touch existing containers."""

    def __init__(self):
        self.calls = []

    def run(self, image, **kwargs):
        self.calls.append(("run", image))
        return Container()

    def get(self, *args, **kwargs):
        raise AssertionError("existing containers must not be inspected or replaced")

    def list(self, *args, **kwargs):
        raise AssertionError("existing containers must not be inspected or replaced")


class Client:
    def __init__(self, **kwargs):
        self.images = Images(**kwargs)
        self.containers = Containers()


def make(monkeypatch, policy, store=None, **kwargs):
    monkeypatch.setattr(manager_module, "settings", replace(manager_module.settings, runner_image_pull_policy=policy))
    instance = RunnerManager.__new__(RunnerManager)
    instance.client, instance.store = Client(**kwargs), store
    return instance


def test_default_policy_pulls_only_when_the_image_is_missing(monkeypatch):
    present = make(monkeypatch, "if-missing", present=True)
    present.ensure_runner_image()
    assert present.client.images.pulled == []
    missing = make(monkeypatch, "if-missing", present=False)
    missing.ensure_runner_image()
    assert missing.client.images.pulled == [manager_module.settings.runner_image]


def test_default_policy_keeps_reporting_pull_failures(monkeypatch):
    broken = make(monkeypatch, "if-missing", present=False, pull_error=APIError("registry down"))
    with pytest.raises(APIError):
        broken.ensure_runner_image()


def test_always_policy_refreshes_even_when_a_local_image_exists(monkeypatch):
    instance = make(monkeypatch, "always", present=True)
    instance.ensure_runner_image()
    assert instance.client.images.pulled == [manager_module.settings.runner_image]


def test_always_policy_falls_back_to_the_local_image_when_the_registry_is_unreachable(monkeypatch, caplog):
    instance = make(monkeypatch, "always", present=True, pull_error=APIError("registry down"))
    instance.ensure_runner_image()
    assert "using the existing local image" in caplog.text


def test_always_policy_fails_clearly_without_any_local_image(monkeypatch):
    instance = make(monkeypatch, "always", present=False, pull_error=APIError("registry down"))
    with pytest.raises(RuntimeError, match="Could not pull runner image"):
        instance.ensure_runner_image()


def test_policy_never_touches_existing_runner_containers(monkeypatch):
    for policy in ("if-missing", "always"):
        instance = make(monkeypatch, policy, present=True)
        instance.ensure_runner_image()
        assert instance.client.containers.calls == []


def test_new_runner_creation_refreshes_the_image_before_starting_the_container(monkeypatch, tmp_path):
    from cryptography.fernet import Fernet

    monkeypatch.setattr(manager_module, "registration_token", lambda *args: "registration-token")
    monkeypatch.setattr(manager_module, "send_email", lambda *args: False)
    monkeypatch.setattr(manager_module, "settings", replace(
        manager_module.settings, runner_image_pull_policy="always", max_runners=3,
        token_encryption_key=Fernet.generate_key().decode()))
    instance = RunnerManager.__new__(RunnerManager)
    instance.client, instance.store = Client(present=True), Store(tmp_path / "m.sqlite3")
    order = []
    original_pull = instance.client.images.pull
    instance.client.images.pull = lambda name: (order.append("pull"), original_pull(name))[1]
    original_run = instance.client.containers.run
    instance.client.containers.run = lambda image, **kw: (order.append("run"), original_run(image, **kw))[1]
    instance.create("repo", "a/b", "https://github.com/a/b", "runner", "pat", 24)
    assert order == ["pull", "run"]
