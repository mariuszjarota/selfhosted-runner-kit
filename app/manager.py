# Copyright (C) 2026 Mariusz Jarota
# SPDX-License-Identifier: GPL-2.0
import logging
import uuid
from datetime import datetime, timedelta, timezone
import docker
from docker.errors import DockerException, ImageNotFound, NotFound
from app.config import settings
from app.github_api import registration_token, list_runners, unregister_runner
from app.notifications import send_email, report_issue
from app.security import encrypt_secret, decrypt_secret
from app.host_health import memory_usage_percent, disk_usage_percent

log = logging.getLogger(__name__)


class RunnerManager:
    def __init__(self, store):
        self.store = store
        self.client = docker.from_env()

    def create(self, scope, target, target_url, name, pat, ttl_hours, labels="sk-runner"):
        if len(self.store.list_runners()) >= settings.max_runners:
            raise ValueError(f"Runner limit reached (MAX_RUNNERS={settings.max_runners}).")
        if not name or len(name) > 48 or not all(c.isalnum() or c in "-_" for c in name):
            raise ValueError("Runner name may contain only letters, numbers, hyphens and underscores (max 48).")
        if ttl_hours and not 1 <= ttl_hours <= settings.max_ttl_hours:
            raise ValueError(f"TTL must be between 1 and {settings.max_ttl_hours} hours.")
        if scope not in {"repo", "org"}:
            raise ValueError("Unsupported runner scope.")
        token = registration_token(scope, target, pat, settings.github_api_url)
        runner_id = str(uuid.uuid4())
        name = f"{name}-{runner_id[:8]}"
        container_name = "skr-runner-" + runner_id[:8]
        env = {"RUNNER_NAME": name, "RUNNER_TOKEN": token, "LABELS": labels,
               "RUNNER_WORKDIR": "/_work", "RUNNER_SCOPE": scope, "DISABLE_AUTO_UPDATE": "true"}
        if scope == "repo":
            env["REPO_URL"] = target_url
        else:
            env["ORG_NAME"] = target
        self.ensure_runner_image()
        try:
            container = self.client.containers.run(
                settings.runner_image, name=container_name, detach=True, environment=env,
                labels={"selfhosted-runner-kit": "true", "skr.id": runner_id},
                mem_limit=settings.runner_memory_limit, nano_cpus=int(settings.runner_cpus * 1_000_000_000),
                pids_limit=settings.runner_pids_limit, network="bridge",
                security_opt=["no-new-privileges:true"],
                tmpfs={"/tmp": "rw,noexec,nosuid,size=64m"})
        except DockerException as exc:
            raise RuntimeError(f"Could not start runner container: {exc}") from exc
        now = datetime.now(timezone.utc)
        expires = (now + timedelta(hours=ttl_hours)).isoformat() if ttl_hours else None
        try:
            self.store.add_runner({"id": runner_id, "name": name, "scope": scope, "target_url": target_url,
                "github_runner_id": None, "container_id": container.id, "status": "starting",
                "created_at": now.isoformat(), "expires_at": expires,
                "github_token_enc": encrypt_secret(pat, settings.token_encryption_key)})
        except Exception:
            container.remove(force=True, v=True)
            raise
        try:
            send_email("Runner created", f"Runner {name} created for {target_url}. Expires: {expires or 'never'}.")
        except Exception:
            log.exception("Runner created but SMTP notification failed")
        return runner_id

    def ensure_runner_image(self):
        """Make the runner image available for a *new* runner container.

        Only newly created runners are affected: existing runner containers keep running the
        image they were started from, so a refresh can never interrupt a job. With the default
        "if-missing" policy an image is pulled only when absent; with "always" it is refreshed
        before each new runner, falling back to the local copy when the registry is unreachable.
        """
        image = settings.runner_image
        if settings.runner_image_pull_policy == "always":
            try:
                self.client.images.pull(image)
                return
            except DockerException as exc:
                try:
                    self.client.images.get(image)
                except ImageNotFound:
                    raise RuntimeError(f"Could not pull runner image {image}: {exc}") from exc
                log.warning("Could not refresh runner image %s (%s); using the existing local image.", image, exc)
                return
        try:
            self.client.images.get(image)
        except ImageNotFound:
            self.client.images.pull(image)

    def remove(self, runner_id, pat=None):
        item = self.store.get_runner(runner_id)
        if not item:
            raise ValueError("Runner not found.")
        errors = []
        effective_pat = pat
        if not effective_pat and item.get("github_token_enc"):
            try:
                effective_pat = decrypt_secret(item["github_token_enc"], settings.token_encryption_key)
            except Exception as exc:
                errors.append("Stored GitHub token could not be decrypted: " + str(exc))
        if effective_pat:
            target = item["target_url"].replace("https://github.com/", "").strip("/")
            try:
                matches = [r for r in list_runners(item["scope"], target, effective_pat, settings.github_api_url)
                           if r.get("name") == item["name"]]
                if matches:
                    unregister_runner(item["scope"], target, matches[0]["id"], effective_pat, settings.github_api_url)
            except Exception as exc:
                errors.append("GitHub unregister failed: " + str(exc))
        try:
            self.client.containers.get(item["container_id"]).remove(force=True, v=True)
        except NotFound:
            pass
        except DockerException as exc:
            errors.append("Docker removal failed: " + str(exc))
        self.store.delete_runner(runner_id)
        try:
            send_email("Runner removed", f"Runner {item['name']} was removed. " + " ".join(errors))
        except Exception:
            log.exception("Runner removed but SMTP notification failed")
        if errors:
            raise RuntimeError("; ".join(errors))
        return True

    def logs(self, runner_id, tail=200):
        item = self.store.get_runner(runner_id)
        if not item:
            raise ValueError("Runner not found.")
        return self.client.containers.get(item["container_id"]).logs(tail=tail, timestamps=True).decode("utf-8", errors="replace")

    def inspect(self, item):
        try:
            container = self.client.containers.get(item["container_id"])
            container.reload()
            state = container.attrs.get("State", {})
            return {"status": state.get("Status", "unknown"), "running": state.get("Running", False),
                    "restarts": state.get("RestartCount", 0), "health": state.get("Health", {}).get("Status", "n/a")}
        except (NotFound, DockerException) as exc:
            return {"status": "missing", "running": False, "restarts": 0, "health": "unknown", "error": str(exc)}

    def check_host_resources(self):
        current = {
            "memory": memory_usage_percent(),
            "disk": disk_usage_percent(settings.data_dir),
        }
        limits = {
            "memory": settings.host_memory_warning_percent,
            "disk": settings.host_disk_warning_percent,
        }
        previous = self.store.setting("resource_alert_state", {"memory": False, "disk": False})
        next_state = {}
        for resource, value in current.items():
            warning = value is not None and value >= limits[resource]
            next_state[resource] = warning
            if warning and not previous.get(resource, False):
                message = f"Host {resource} usage reached {value}% (warning threshold: {limits[resource]}%)."
                try:
                    send_email(f"Host {resource} usage warning", message)
                    report_issue(f"Host {resource} usage warning", message, self.store)
                except Exception:
                    log.exception("Host resource warning delivery failed")
            elif previous.get(resource, False) and not warning:
                try:
                    send_email(f"Host {resource} usage recovered", f"Host {resource} usage is now {value}%.")
                except Exception:
                    log.exception("Host resource recovery notification failed")
        self.store.set_setting("resource_alert_state", next_state)

    def tick(self):
        now = datetime.now(timezone.utc)
        self.check_host_resources()
        for item in self.store.list_runners():
            expires = datetime.fromisoformat(item["expires_at"]) if item["expires_at"] else None
            if expires and expires <= now:
                try:
                    self.remove(item["id"])
                except Exception:
                    log.exception("TTL cleanup failed for %s", item["name"])
                continue
            if expires and not item["warned_at"] and expires - now <= timedelta(hours=settings.expiry_warning_hours):
                try:
                    send_email("Runner expiry warning", f"Runner {item['name']} expires at {expires.isoformat()}.")
                    self.store.update_runner(item["id"], warned_at=now.isoformat())
                except Exception:
                    log.exception("Expiry notification failed")
            health = self.inspect(item)
            if not health["running"]:
                failures = int(item["health_failures"]) + 1
                self.store.update_runner(item["id"], status="unhealthy", health_failures=failures,
                                         last_error=health.get("error", health["status"]))
                if failures == settings.health_failure_threshold:
                    message = f"Runner {item['name']} failed {failures} health checks. State: {health}"
                    try:
                        send_email("Runner health failure", message)
                        report_issue("Runner health check failed", message, self.store)
                    except Exception:
                        log.exception("Health alert delivery failed")
            else:
                self.store.update_runner(item["id"], status=health["status"], health_failures=0, last_error="")
