"""OBS retention and authenticated visibility across independent app runtimes."""
import logging
import time
from types import SimpleNamespace

from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
import pytest

from umeko.config import ModelConfig, Settings
from umeko.host.obs_checkpoints import CheckpointError
from umeko.operations_logs import OpsObjects, OperationsLogs, RETENTION_SECONDS, _marker
from umeko.server.admin import create_admin_app
from umeko.server.app import create_app
from umeko.server.managed_runtime import ManagedRuntime
from umeko.server.operations import ErrorLogsMiddleware


class MemoryObjects:
    def __init__(self):
        self.files = {}
        self.reject_write = False

    def write_log(self, key, payload):
        self.files[key] = payload
        if self.reject_write:
            raise CheckpointError("simulated lost acknowledgment after commit")

    def page(self, marker):
        hits = sorted(key for key in self.files if key.startswith("logs/") and (not marker or key > marker))
        return hits[:32], hits[31] if len(hits) > 32 else None

    def read(self, key, target, limit):
        assert len(self.files[key]) <= limit
        target.write(self.files[key])

    def remove_log(self, key):
        self.files.pop(key, None)


def _finish(collector):
    collector.stop()
    assert collector._thread is None or not collector._thread.is_alive()


def test_capture_unready_mcp_and_read_from_different_admin(monkeypatch, tmp_path):
    monkeypatch.setenv("UMEKO_OPS_LOG_INSTANCE", "replica-a")
    monkeypatch.setenv("UMEKO_BUILD_REVISION", "012345abc")
    shared = MemoryObjects()
    settings = Settings(ModelConfig("fixture", "fixture-key", "https://models.example.invalid/v1"),
                        base_path="/team/work", admin_base_path="/team/ops")
    collector_a = OperationsLogs(shared)
    collector_b = OperationsLogs(shared)
    app_a = create_app(settings, data_root=tmp_path / "db-a", workspace_root=tmp_path / "out-a",
                       operations_logs=collector_a)
    app_b = create_app(settings, data_root=tmp_path / "db-b", workspace_root=tmp_path / "out-b",
                       operations_logs=collector_b)
    store_b = app_b.state.store
    admin_b = create_admin_app(settings, app_b.state.agent_service, store_b)
    machine = app_a.state.agent_service.identity_store.create("machine", ["tasks:read"])
    admin = store_b.create_user("ops-admin", "fixture-password", role="admin")
    ordinary = store_b.create_user("ops-ordinary", "fixture-password")
    trace = "aabbccddeeff0011"
    # Mount without entering the child's lifespan so the readiness response
    # still ships through the request-level collector.
    try:
        with TestClient(admin_b) as client:
            # Exercise the mis-mounted case via an outer host without the child's lifespan.
            outer = FastAPI()
            outer.mount("/team/work", app_a)
            with TestClient(outer, raise_server_exceptions=False, base_url="http://localhost") as before_start:
                assert before_start.get("/team/work/admin/v1/diagnostics/logs").status_code == 404
                response = before_start.post("/team/work/agent/image-qc/mcp", headers={
                    "Authorization": "Bearer " + machine["token"], "X-Request-ID": trace,
                    "Accept": "application/json, text/event-stream",
                }, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            assert response.status_code == 503, response.text
            assert response.json()["code"] == "mcp_lifespan_unavailable"
            assert response.headers["retry-after"] == "5"
            assert response.headers["x-umeko-request-id"] == trace
            collector_a.flush()
            path = "/team/ops/admin/v1/diagnostics/logs"
            assert client.get(path).status_code == 401
            client.cookies.set("umeko_admin", store_b.issue_token(ordinary["id"]), path="/team/ops")
            assert client.get(path).status_code == 401
            client.cookies.set("umeko_admin", store_b.issue_token(admin["id"]), path="/team/ops")
            reply = client.get(path, params={"protocol": "mcp", "request_id": trace})
            assert reply.status_code == 200, reply.text
            assert reply.headers["cache-control"] == "no-store"
            guide = client.get("/team/ops/guide/admin/monitoring/")
            assert guide.status_code == 200 and "/internal/umeko/startup/retry" in guide.text
            event, = reply.json()["events"]
            assert event["request_id"] == trace and event["instance"] == "replica-a"
            assert event["revision"] == "012345abc"
            assert event["status"] == 503 and event["kind"] == "http_error"
            assert machine["token"] not in reply.text
    finally:
        _finish(collector_a)
        _finish(collector_b)
        for app in (app_a, app_b):
            app.state.agent_service.run_manager.shutdown()
            app.state.agent_service.task_service.stop()


def test_retention_retry_and_only_reserved_keys():
    now = [1_000_000]
    shared = MemoryObjects()
    writer = OperationsLogs(shared, clock=lambda: now[0])
    reader = OperationsLogs(shared, clock=lambda: now[0])
    try:
        writer.record("http_error", status=500)
        shared.reject_write = True
        with pytest.raises(CheckpointError):
            writer.flush()
        shared.reject_write = False
        writer.flush()
        assert len(shared.files) == 1
        assert len(reader.query().events) == 1
        now[0] += RETENTION_SECONDS
        assert not reader.query(minutes=120).events
        unrelated = {"sessions/checkpoint.zip": b"checkpoint", "logs/unowned.txt": b"keep"}
        shared.files.update(unrelated)
        reader.rotate()
        assert shared.files == unrelated
    finally:
        _finish(writer)
        _finish(reader)


def test_log_messages_stacks_and_forwarded_headers_are_sanitized():
    shared = MemoryObjects()
    collector = OperationsLogs(shared)
    app = FastAPI()

    @app.get("/mcp")
    def broken():
        try:
            raise LookupError("secret-value-in-exception")
        except LookupError:
            logging.getLogger("mcp.test").exception("raw log with secret-marker")
        raise HTTPException(502, "fixture-error")

    app.add_middleware(ErrorLogsMiddleware, collector=collector)
    try:
        collector.start()
        with TestClient(app) as client:
            response = client.get("/mcp", headers={"X-Request-ID": "secret-marker"})
        assert response.status_code == 502
        request_id = response.headers["x-umeko-request-id"]
        assert request_id != "secret-marker"
        collector.flush()
        events = collector.query(request_id=request_id).events
        assert {event.kind for event in events} == {"log", "http_error"}
        assert any(event.exception == "LookupError" and event.frames for event in events)
        for payload in shared.files.values():
            assert b"secret" not in payload and b"fixture-error" not in payload
    finally:
        _finish(collector)


def test_private_runtime_logs_remain_available_when_factory_fails():
    shared = MemoryObjects()
    reader = OperationsLogs(shared)
    app = FastAPI()

    def create():
        raise RuntimeError("fixture factory failed")

    def authorize(request: Request):
        if request.headers.get("X-Test-Admin") != "yes":
            raise HTTPException(401)

    runtime = ManagedRuntime(create, operations_logs=reader)
    app.include_router(runtime.operations_router(authorize=authorize), prefix="/private")
    with TestClient(app) as client:
        assert client.get("/private/logs").status_code == 401
        result = client.get("/private/logs", headers={"X-Test-Admin": "yes"})
        assert result.json() == {"events": [], "partial": False, "retention_seconds": 7200}
        assert result.headers["cache-control"] == "no-store"


def test_obs_list_and_delete_use_only_private_log_prefix():
    calls = []

    class Client:
        @staticmethod
        def listObjects(bucket, *, prefix, marker, max_keys):
            calls.append((bucket, prefix, marker, max_keys))
            names = ["fixture/logs/item", "fixture/checkpoint.zip"]
            return SimpleNamespace(status=200, body=SimpleNamespace(
                contents=[SimpleNamespace(key=key) for key in names], is_truncated=True, next_marker=None))

        @staticmethod
        def deleteObject(bucket, key):
            calls.append((bucket, key))
            return SimpleNamespace(status=204)

    objects = OpsObjects.__new__(OpsObjects)
    objects.bucket, objects.prefix, objects.client = "fixture-bucket", "fixture", Client()
    assert objects.page("logs/marker") == (["logs/item"], "logs/item")
    assert calls == [("fixture-bucket", "fixture/logs/", "fixture/logs/marker", 32)]
    with pytest.raises(ValueError):
        objects.remove_log("checkpoints/item.zip")
    key = _marker(25) + "0" * 32 + ".json"
    objects.remove_log(key)
    assert calls[-1] == ("fixture-bucket", f"fixture/{key}")



def test_periodic_upload_includes_independent_worker_errors_and_expires(monkeypatch):
    monkeypatch.setattr("umeko.operations_logs.FLUSH_SECONDS", 0.01)
    now = [1_000_000]
    shared = MemoryObjects()
    first = OperationsLogs(shared, clock=lambda: now[0])
    second = OperationsLogs(shared, clock=lambda: now[0])
    try:
        first.record("log")
        second.record("http_error", status=500)
        deadline = time.monotonic() + 3
        while len(shared.files) < 2 and time.monotonic() < deadline:
            time.sleep(.01)
        events = first.query().events
        assert len(events) == 2
        assert len({event.worker for event in events}) == 2
        now[0] += RETENTION_SECONDS
        deadline = time.monotonic() + 3
        while shared.files and time.monotonic() < deadline:
            time.sleep(.01)
        assert not shared.files
    finally:
        _finish(first)
        _finish(second)


def test_opt_in_obs_is_independent_of_workspace_mode(monkeypatch):
    monkeypatch.setenv("UMEKO_OPS_LOGS", "true")
    monkeypatch.setenv("UMEKO_OPS_OBS_BUCKET", "logs-fixture")
    monkeypatch.setenv("UMEKO_OPS_OBS_PREFIX", "separate")
    captured = []

    def configured(**values):
        captured.append(values)
        return MemoryObjects()

    monkeypatch.setattr(OpsObjects, "configured", configured)
    collector = OperationsLogs.from_environment()
    assert isinstance(collector.objects, MemoryObjects)
    assert captured == [{"timeout": 3, "retries": 0, "bucket": "logs-fixture", "prefix": "separate"}]
    monkeypatch.setenv("UMEKO_OPS_LOGS", "false")
    assert OperationsLogs.from_environment() is None
