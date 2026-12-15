"""Runtime controls for the host's optional browser tool."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from importlib.util import find_spec
import logging
from threading import BoundedSemaphore
from typing import Literal
from uuid import uuid4

from fastapi import BackgroundTasks, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from umeko.config import Settings, apply_overrides
from umeko.host.browser_runtime import approved_digest, browser_roots, resolve_browser, validate_source
from umeko.server.admin_files import _json_mutation
from umeko.skills.browser import BrowserSession

logger = logging.getLogger(__name__)


class BrowserConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    enabled: StrictBool
    executable_path: str = Field(default="", max_length=1024)
    obs_key: str = Field(default="", max_length=1024)


class BrowserUpdate(BrowserConfig):
    expected_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


class BrowserSettings(BrowserConfig):
    sha256: str
    instance: str
    sandbox: bool
    dependencies_installed: bool
    allowed_directories: list[str]
    filebed_configured: bool
    approval_key: str


class BrowserProbe(BaseModel):
    id: str
    instance: str
    status: Literal["running", "succeeded", "failed"] = "running"
    version: str = ""
    executable_path: str = ""
    sha256: str = ""
    error: str = ""


def _candidate(service, payload: BrowserConfig) -> Settings:
    path, key = payload.executable_path, payload.obs_key
    validate_source(key, path, service.data_root, service.admin_filebed)
    digest = approved_digest(key, service.admin_filebed) if key and payload.enabled else ""
    return replace(service.settings, browser_enabled=payload.enabled, browser_executable_path=path,
                   browser_obs_key=key, browser_sha256=digest)


def _run_probe(service, payload, probe, slot):
    try:
        candidate = _candidate(service, payload.model_copy(update={"enabled": True}))
        probe.sha256 = candidate.browser_sha256
        path = resolve_browser(candidate, service.data_root, filebed=service.admin_filebed)
        probe.executable_path = path or ""
        session = BrowserSession(service.data_root, candidate.download,
                                 sandbox=candidate.browser_sandbox, executable=lambda: path)
        try:
            probe.version = session.probe()
        finally:
            session.close()
        probe.status = "succeeded"
    except (ValueError, RuntimeError) as exc:
        probe.error = str(exc)
    except Exception:
        logger.exception("Browser probe failed, id=%s", probe.id)
        probe.error = "浏览器启动失败，请检查 Playwright 依赖和运行权限。"
    finally:
        slot.release()
    if probe.status != "succeeded":
        probe.status = "failed"
    with service.store.connect() as db:
        db.execute("UPDATE browser_probes SET result=? WHERE id=?", (probe.model_dump_json(), probe.id))


def mount_admin_browser(app, service) -> None:
    route = "/admin/v1/browser"
    tags = ["server files"]
    json_only = [Depends(_json_mutation)]
    instance = app.state.files_instance
    probe_slot = BoundedSemaphore(1)

    @app.get(route, tags=tags)
    def browser_settings(response: Response) -> BrowserSettings:
        response.headers["Cache-Control"] = "no-store"
        current = apply_overrides(service.settings, service.store.config())
        filebed = service.admin_filebed
        return BrowserSettings(
            instance=instance, enabled=current.browser_enabled, sandbox=current.browser_sandbox,
            executable_path=current.browser_executable_path, obs_key=current.browser_obs_key,
            sha256=current.browser_sha256, filebed_configured=filebed.configured, approval_key=filebed.browser_approval,
            allowed_directories=[str(path) for path in browser_roots()],
            dependencies_installed=all(find_spec(name) is not None for name in ("playwright", "cryptography")),
        )

    @app.put(route, tags=tags, dependencies=json_only)
    def configure_browser(payload: BrowserUpdate, request: Request, response: Response) -> BrowserSettings:
        try:
            candidate = _candidate(service, payload)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if payload.expected_sha256 and candidate.browser_sha256 != payload.expected_sha256:
            raise HTTPException(409, "测试后批准版本已改变，请重新测试。")
        service.store.set_config({
            "BROWSER_ENABLED": str(candidate.browser_enabled).lower(),
            "BROWSER_EXECUTABLE_PATH": candidate.browser_executable_path,
            "BROWSER_OBS_KEY": candidate.browser_obs_key,
            "BROWSER_SHA256": candidate.browser_sha256,
        })
        logger.info("Browser configuration changed by %s, enabled=%s, sha256=%s",
                    request.state.admin["id"], candidate.browser_enabled, candidate.browser_sha256)
        return browser_settings(response)

    @app.post(route + "/probe", tags=tags, dependencies=json_only, status_code=202)
    def probe_browser(payload: BrowserConfig, request: Request, background: BackgroundTasks) -> BrowserProbe:
        if not probe_slot.acquire(blocking=False):
            raise HTTPException(409, "当前实例正在测试浏览器，请稍后再试。")
        try:
            probe = BrowserProbe(id=uuid4().hex, instance=instance)
            stamp = datetime.now(timezone.utc)
            expires = (stamp + timedelta(minutes=10)).isoformat()
            with service.store.connect() as db:
                db.execute("DELETE FROM browser_probes WHERE expires_at<=?", (stamp.isoformat(),))
                db.execute("INSERT INTO browser_probes(id,expires_at,result) VALUES (?,?,?)",
                           (probe.id, expires, probe.model_dump_json()))
            logger.info("Browser probe by %s, instance=%s, id=%s", request.state.admin["id"], instance, probe.id)
            background.add_task(_run_probe, service, payload, probe.model_copy(), probe_slot)
        except BaseException:
            probe_slot.release()
            raise
        return probe

    @app.get(route + "/probe/{probe_id}", tags=tags)
    def browser_probe_status(probe_id: str, response: Response) -> BrowserProbe:
        response.headers["Cache-Control"] = "no-store"
        with service.store.connect() as db:
            row = db.execute("SELECT result FROM browser_probes WHERE id=? AND expires_at>?",
                             (probe_id, datetime.now(timezone.utc).isoformat())).fetchone()
        if row is None:
            raise HTTPException(404, "测试记录不存在或已过期。")
        return BrowserProbe.model_validate_json(row["result"])
