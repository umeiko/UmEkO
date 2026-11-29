"""Opt-in lifecycle boundary for embedding UmEkO in a long-lived ASGI host."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.routing import Mount

from umeko.config import normalize_base_path
from umeko.operations_logs import ErrorPage
from umeko.server.operations import LogLimit, LogMinutes, Protocol, RequestID, read_errors
from umeko.startup_diagnostics import StartupCleanupFailed, StartupJournal, startup_phase


class ManagedRuntime:
    """One runtime per host event loop; each failed attempt uses a new app."""

    def __init__(self, create_app, *, operations_logs=None):
        self._factory = create_app
        self._operations_logs = operations_logs
        self._journal = StartupJournal()
        self._state = "idle"
        self._attempt = None
        self._app = None
        self._loop = None
        self._stop = None

    def diagnostics(self):
        return {**self._journal.snapshot(), "state": self._state}

    def _start(self, *, retry=False):
        self._state = "starting"
        self._attempt = asyncio.create_task(self._run(retry), name="umeko-runtime")

    @asynccontextmanager
    async def lifespan(self):
        if self._loop is not None or self._state != "idle":
            raise RuntimeError("Create a new ManagedRuntime for each host lifespan")
        self._loop = asyncio.get_running_loop()
        self._stop = asyncio.Event()
        self._start()
        try:
            yield
        finally:
            self._state = "stopping"
            self._app = None
            self._stop.set()
            try:
                await self._attempt
            finally:
                self._state = "stopped"
                self._journal.record("managed", "stopped")

    def retry(self, instance_id):
        """Schedule one local retry. Call only from the owning ASGI event loop."""
        if instance_id != self._journal.instance_id:
            raise HTTPException(409, "Wrong instance; target the failed instance directly")
        if asyncio.get_running_loop() is not self._loop:
            raise HTTPException(503, "Runtime must be controlled from its host event loop")
        if self._state == "starting":
            return "starting"
        if self._state != "failed":
            raise HTTPException(409, "Only a failed startup can be retried")
        self._start(retry=True)
        return "starting"

    async def _run(self, retry):
        entered = False
        with self._journal.activate(retry=retry):
            try:
                with startup_phase("construct"):
                    app = await asyncio.to_thread(self._factory)
                    if self._operations_logs is None:
                        self._operations_logs = getattr(app.state, "operations_logs", None)
                # Enter AND exit in this task: MCP's AnyIO task group is task-affine.
                with startup_phase("managed"):
                    async with app.router.lifespan_context(app) as state:
                        entered = True
                        if not self._stop.is_set():
                            self._app = app, state
                            self._state = "ready"
                            self._journal.record("managed", "ready")
                        await self._stop.wait()
            except Exception as exc:
                # A failed teardown may have left workers running. Never start a
                # second graph in that process; recycle the instance instead.
                self._app = None
                if not self._stop.is_set():
                    self._state = ("restart_required" if entered or isinstance(exc, StartupCleanupFailed)
                                   else "failed")

    async def __call__(self, scope, receive, send):
        active = self._app
        if active is None:
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1013})
            else:
                response = JSONResponse({"detail": "UmEkO runtime is unavailable"}, status_code=503)
                await response(scope, receive, send)
            return
        app, state = active
        if state:
            scope = {**scope, "state": {**scope.get("state", {}), **state}}
        await app(scope, receive, send)

    def operations_router(self, *, authorize):
        """Mount only on a private host, with its mandatory admin dependency.

        The dependency must reject unauthorized requests and enforce the host's
        write-request policy (including CSRF protection for cookie auth).
        """
        if not callable(authorize):
            raise TypeError("An administrator authorization dependency is required")
        router = APIRouter(dependencies=[Depends(authorize)], include_in_schema=False)

        @router.get("/startup")
        async def startup_diagnostics():
            return JSONResponse(self.diagnostics(), headers={
                "Cache-Control": "no-store",
                "Content-Disposition": 'attachment; filename="umeko-startup.json"',
            })

        @router.get("/logs")
        def error_logs(
            response: Response, minutes: LogMinutes = 15, limit: LogLimit = 50,
            request_id: RequestID = None, protocol: Protocol | None = None,
        ) -> ErrorPage:
            return read_errors(self._operations_logs, response, minutes, limit, request_id, protocol)

        @router.post("/startup/retry", status_code=202)
        async def retry_startup(payload: RetryTarget):
            return {"state": self.retry(payload.instance_id)}

        return router


class RetryTarget(BaseModel):
    instance_id: str = Field(pattern=r"^[a-f0-9]{32}$")


def mount_managed_runtime(
    host, mount_path, create_app, *, operations_prefix=None, authorize=None, operations_logs=None,
):
    """Mount UmEkO and compose its lifecycle with the FastAPI host's lifecycle.

    Register while constructing the host, before serving requests. FastAPI's
    include_router preserves host startup, shutdown and lifespan state.
    """
    if not _valid_mount(mount_path):
        raise ValueError("Use a non-root absolute path without a trailing slash for UmEkO")
    if (operations_prefix is None) != (authorize is None):
        raise ValueError("Private operations require both a prefix and administrator authorization")
    if operations_prefix is not None:
        if not _valid_mount(operations_prefix):
            raise ValueError("Invalid private operations prefix")
        if _overlapping_mounts(mount_path, operations_prefix):
            raise ValueError("UmEkO and private operations need separate paths")
    existing = getattr(host.state, "umeko_managed_paths", ())
    requested = [mount_path] if operations_prefix is None else [mount_path, operations_prefix]
    mounted = tuple(route.path or "/" for route in host.routes if isinstance(route, Mount))
    if any(_overlapping_mounts(left, right) for left in (*existing, *mounted) for right in requested):
        raise ValueError("UmEkO runtime or operations path is already registered")
    runtime = ManagedRuntime(create_app, operations_logs=operations_logs)

    @asynccontextmanager
    async def lifespan(_host):
        async with runtime.lifespan():
            yield

    owner = APIRouter(lifespan=lifespan)
    if operations_prefix is not None:
        owner.include_router(runtime.operations_router(authorize=authorize), prefix=operations_prefix)
    host.include_router(owner)
    host.mount(mount_path, runtime)
    host.state.umeko_managed_paths = (*existing, *requested)
    return runtime


def _valid_mount(path):
    try:
        normalized = normalize_base_path(path)
    except (AttributeError, RuntimeError):
        normalized = ""
    return bool(normalized) and normalized == path


def _overlapping_mounts(first, second):
    return ("/" in {first, second} or first == second
            or first.startswith(second + "/") or second.startswith(first + "/"))
