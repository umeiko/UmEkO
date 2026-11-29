import asyncio
from contextlib import asynccontextmanager
import json
import time
from threading import Event

from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
import pytest

from umeko.config import ModelConfig, Settings
from umeko.server.app import create_app
from umeko.server.managed_runtime import ManagedRuntime
from umeko.startup_diagnostics import PREFIX, StartupCleanupFailed, StartupJournal, export_events, startup_phase


def wait_for(read, expected):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        value = read()
        if value == expected:
            return
        time.sleep(.02)
    pytest.fail(f"expected {expected!r}, got {value!r}")


def host_for(runtime, prefix=""):
    @asynccontextmanager
    async def lifespan(_app):
        async with runtime.lifespan():
            yield

    app = FastAPI(lifespan=lifespan, root_path=prefix)

    @app.get("/health")
    def health():
        return {"host": "ok"}

    async def authorize(request: Request):
        if request.headers.get("Authorization") != "Bearer synthetic-ops":
            raise HTTPException(401)

    app.include_router(runtime.operations_router(authorize=authorize), prefix="/private/ops")
    app.mount("/engine", runtime)
    return app


@pytest.mark.parametrize("prefix", ["", "/team/documents"])
def test_managed_runtime_retries_once_and_keeps_host_up(tmp_path, prefix):
    attempts = []
    release = Event()

    def make():
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("secret-password postgres://example.invalid")
        assert release.wait(10)
        return create_app(Settings(ModelConfig("fixture", "fixture-key", "https://unused.invalid")),
                          data_root=tmp_path / "data", workspace_root=tmp_path / "work")

    runtime = ManagedRuntime(make)
    path = prefix + "/private/ops/startup"
    headers = {"Authorization": "Bearer synthetic-ops"}
    with TestClient(host_for(runtime, prefix)) as client:
        def snapshot():
            return client.get(path, headers=headers)

        try:
            wait_for(lambda: snapshot().json()["state"], "failed")
            assert client.get(prefix + "/health").json() == {"host": "ok"}
            assert client.get(prefix + "/engine/health").status_code == 503
            assert client.get(path).status_code == 401
            report = snapshot()
            assert report.headers["cache-control"] == "no-store"
            assert "attachment;" in report.headers["content-disposition"]
            assert "secret-password" not in report.text
            assert "example.invalid" not in report.text
            target = {"instance_id": report.json()["instance_id"]}
            assert client.post(path + "/retry", json=target).status_code == 401
            assert client.post(path + "/retry", json={"instance_id": "0" * 32},
                               headers=headers).status_code == 409
            for _ in range(3):
                result = client.post(path + "/retry", json=target, headers=headers)
                assert result.status_code == 202
                assert result.json()["state"] == "starting"
        finally:
            release.set()
        wait_for(lambda: snapshot().json()["state"], "ready")
        assert len(attempts) == 2
        assert client.get(prefix + "/engine/health").status_code == 200
        assert client.get(prefix + "/engine/agent/image-qc/.well-known/agent-card.json").status_code == 200
        assert client.post(path + "/retry", json=target, headers=headers).status_code == 409
    assert runtime.diagnostics()["state"] == "stopped"


@pytest.mark.parametrize("cleanup_failed", [False, True])
def test_retries_after_lifespan_failure_only_if_cleanup_succeeded(cleanup_failed):
    calls = []

    @asynccontextmanager
    async def child_lifespan(_app):
        calls.append(asyncio.current_task())
        try:
            if len(calls) == 1:
                raise RuntimeError("scheduler failed")
            yield
        finally:
            assert asyncio.current_task() is calls[-1]
            if cleanup_failed:
                raise StartupCleanupFailed("could not release ownership")

    runtime = ManagedRuntime(lambda: FastAPI(lifespan=child_lifespan))
    path = "/private/ops/startup"
    with TestClient(host_for(runtime), headers={"Authorization": "Bearer synthetic-ops"}) as client:
        wait_for(lambda: client.get(path).json()["state"], "restart_required" if cleanup_failed else "failed")
        target = {"instance_id": runtime.diagnostics()["instance_id"]}
        response = client.post(path + "/retry", json=target)
        assert response.status_code == (409 if cleanup_failed else 202)
        if not cleanup_failed:
            wait_for(lambda: client.get(path).json()["state"], "ready")
            assert len(calls) == 2


def test_container_log_export_is_bounded_and_does_not_copy_messages(caplog):
    journal = StartupJournal()
    with journal.activate(), pytest.raises(OSError):
        with startup_phase("database"):
            raise OSError("secret-password")
    assert "secret-password" not in caplog.text
    line = caplog.records[-1].getMessage()
    assert line.startswith(PREFIX)
    raw = json.loads(line[len(PREFIX):])
    raw["dsn"] = "secret"
    raw["schema_alias"] = ["invalid", "secret"]
    report = export_events(["raw traceback secret", PREFIX + "{not-json\n",
                            PREFIX + json.dumps(raw)] * 700)
    assert len(report["events"]) == 512
    assert report["events"][-1]["code"] == "filesystem_error"
    assert "secret" not in json.dumps(report)
    assert report["events"][-1]["stage"] == "database"
