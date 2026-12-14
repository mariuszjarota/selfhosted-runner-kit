# Copyright (C) 2026 Mariusz Jarota
# SPDX-License-Identifier: GPL-2.0
import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from fastapi import FastAPI, Request, Form, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from app.config import settings, validate_settings
from app.security import verify_password, new_session, valid_session, new_totp_secret, verify_totp, totp_uri
from app.store import Store
from app.manager import RunnerManager
from app.github_api import parse_target, parse_org
from app.notifications import send_email
from app.updates import UpdateError, UpdateManager
from app.version import installed_version

logging.basicConfig(level=settings.log_level)
store = Store(settings.data_dir / "runner-kit.sqlite3")
installed = installed_version()
manager = None
updates = None


@asynccontextmanager
async def lifespan(app):
    global manager, updates
    validate_settings()
    manager = RunnerManager(store)
    updates = UpdateManager(store, repository=settings.update_repository, api_url=settings.github_api_url,
                            installed=installed, updates_dir=settings.data_dir / "updates",
                            default_policy=settings.update_policy,
                            default_interval=settings.update_check_interval_hours)
    task = asyncio.create_task(scheduler())
    yield
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


app = FastAPI(title="Self-hosted Runner Kit", docs_url=None, redoc_url=None, lifespan=lifespan)
app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")


def authenticated(request):
    token = request.cookies.get("skr_session", "")
    if not token or not valid_session(token, settings.session_secret, settings.session_ttl_hours * 3600):
        raise HTTPException(401, "Authentication required")


def error(exc, status=400):
    return JSONResponse({"error": str(exc)}, status_code=status)


async def scheduler():
    while True:
        try:
            manager.tick()
        except Exception:
            logging.exception("Scheduler iteration failed")
        try:
            # Release checks do network I/O; keep them off the event loop. A failure here must
            # never affect runner management or the health endpoint.
            await asyncio.to_thread(updates.tick)
        except Exception:
            logging.exception("Update manager iteration failed")
        await asyncio.sleep(max(15, settings.scheduler_interval))


@app.get("/healthz")
def healthz():
    try:
        manager.client.ping()
        return {"status": "ok", "docker": "reachable"}
    except Exception as exc:
        raise HTTPException(503, f"Docker unavailable: {exc}") from exc


@app.get("/", response_class=HTMLResponse)
def index():
    return (Path(__file__).parent / "static" / "index.html").read_text()


@app.post("/api/login")
def login(password: str = Form(...), totp: str = Form("")):
    if not verify_password(password, settings.master_password_hash):
        raise HTTPException(401, "Invalid password")
    secret = store.setting("totp_secret")
    if secret and not verify_totp(secret, totp):
        raise HTTPException(401, "Invalid two-factor code")
    response = JSONResponse({"ok": True})
    response.set_cookie("skr_session", new_session(settings.session_secret), httponly=True,
                        secure=settings.cookie_secure, samesite="strict",
                        max_age=settings.session_ttl_hours * 3600, path="/")
    return response


@app.post("/api/logout")
def logout():
    response = JSONResponse({"ok": True})
    response.delete_cookie("skr_session", path="/")
    return response


@app.get("/api/status")
def status(request: Request):
    authenticated(request)
    info = manager.client.info()
    return {"runners": store.list_runners(), "host": {"memory_total": info.get("MemTotal"),
            "containers": info.get("Containers"), "docker_version": info.get("ServerVersion")},
            "totp_enabled": bool(store.setting("totp_secret")), "version": str(installed)}


@app.post("/api/runners")
def create_runner(request: Request, scope: str = Form(...), url: str = Form(...),
                  name: str = Form(...), pat: str = Form(...),
                  ttl_hours: int = Form(settings.default_ttl_hours), labels: str = Form("sk-runner")):
    authenticated(request)
    try:
        parsed_scope, target, canonical = parse_target(url) if scope == "repo" else parse_org(url)
        runner_id = manager.create(parsed_scope, target, canonical, name, pat, ttl_hours, labels)
        return {"id": runner_id}
    except Exception as exc:
        return error(exc)


@app.delete("/api/runners/{runner_id}")
def delete_runner(request: Request, runner_id: str, pat: str = Form("")):
    authenticated(request)
    try:
        manager.remove(runner_id, pat or None)
        return {"ok": True}
    except Exception as exc:
        return error(exc)


@app.post("/api/runners/{runner_id}/extend")
def extend_runner(request: Request, runner_id: str, hours: int = Form(24)):
    authenticated(request)
    item = store.get_runner(runner_id)
    if not item:
        raise HTTPException(404, "Runner not found")
    if not 1 <= hours <= settings.max_ttl_hours:
        raise HTTPException(400, "Invalid extension period")
    base = datetime.fromisoformat(item["expires_at"]) if item["expires_at"] else datetime.now(timezone.utc)
    expiry = max(base, datetime.now(timezone.utc)) + timedelta(hours=hours)
    store.update_runner(runner_id, expires_at=expiry.isoformat(), warned_at=None)
    return {"expires_at": expiry.isoformat()}


@app.get("/api/runners/{runner_id}/logs")
def runner_logs(request: Request, runner_id: str):
    authenticated(request)
    try:
        return {"logs": manager.logs(runner_id)}
    except Exception as exc:
        return error(exc, 404)


@app.post("/api/2fa/setup")
def setup_2fa(request: Request, code: str = Form("")):
    authenticated(request)
    pending = store.setting("totp_pending")
    if not pending:
        pending = new_totp_secret()
        store.set_setting("totp_pending", pending)
    if code:
        if not verify_totp(pending, code):
            raise HTTPException(400, "Invalid TOTP code")
        store.set_setting("totp_secret", pending)
        store.set_setting("totp_pending", None)
        return {"enabled": True}
    return {"secret": pending, "otpauth": totp_uri(pending)}


@app.delete("/api/2fa")
def disable_2fa(request: Request, code: str = Form(...)):
    authenticated(request)
    secret = store.setting("totp_secret")
    if not secret or not verify_totp(secret, code):
        raise HTTPException(400, "Invalid TOTP code")
    store.set_setting("totp_secret", None)
    return {"enabled": False}


@app.post("/api/test-email")
def test_email(request: Request):
    authenticated(request)
    try:
        if not send_email("Self-hosted Runner Kit test", "SMTP delivery is configured correctly."):
            raise ValueError("SMTP is not configured in .env")
        return {"sent": True}
    except Exception as exc:
        return error(exc)


@app.get("/api/updates")
def updates_status(request: Request):
    authenticated(request)
    return updates.status()


@app.post("/api/updates/check")
def updates_check(request: Request):
    authenticated(request)
    return updates.check(source="manual")


@app.post("/api/updates/settings")
def updates_settings(request: Request, policy: str = Form(...), interval_hours: int = Form(...),
                     confirm_automatic: bool = Form(False)):
    authenticated(request)
    try:
        updates.configure(policy, interval_hours, confirm_automatic)
        return updates.status()
    except UpdateError as exc:
        return error(exc, exc.status)


@app.post("/api/updates/apply")
def updates_apply(request: Request, version: str = Form(...)):
    authenticated(request)
    try:
        updates.request_update(version)
        return JSONResponse(updates.status(), status_code=202)
    except UpdateError as exc:
        return error(exc, exc.status)


@app.delete("/api/updates/request")
def updates_cancel(request: Request):
    authenticated(request)
    return {"cancelled": updates.cancel_request()}


@app.get("/api/health")
def detailed_health(request: Request):
    authenticated(request)
    return {"docker": manager.client.ping(), "runners": [
        {"id": item["id"], "name": item["name"], **manager.inspect(item)} for item in store.list_runners()]}
