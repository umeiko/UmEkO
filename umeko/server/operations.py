"""HTTP adapters for operational errors and private diagnostics."""
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import HTTPException, Query, Response
from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse

from umeko.host.obs_checkpoints import CheckpointError
from umeko.operations_logs import ErrorPage, TRACE_ID, _SCOPE

LogMinutes = Annotated[int, Query(ge=1, le=120)]
LogLimit = Annotated[int, Query(ge=1, le=200)]
RequestID = Annotated[str | None, Query(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")]
Protocol = Literal["mcp", "a2a", "rest", "http", "background"]


def read_errors(collector, response, minutes, limit, request_id, protocol) -> ErrorPage:
    response.headers["Cache-Control"] = "no-store"
    if collector is None:
        raise HTTPException(503, "OBS operations logs are not enabled", headers={"Cache-Control": "no-store"})
    try:
        return collector.query(minutes=minutes, limit=limit, request_id=request_id, protocol=protocol)
    except (CheckpointError, OSError, ValueError) as exc:
        raise HTTPException(503, "OBS operations logs are unavailable",
                            headers={"Cache-Control": "no-store"}) from exc


def add_admin_error_route(app, collector):
    @app.get("/admin/v1/diagnostics/logs", tags=["monitoring"],
             responses={503: {"description": "OBS operations logs are disabled, unavailable or busy"}})
    def operations_error_logs(
        response: Response, minutes: LogMinutes = 15, limit: LogLimit = 50,
        request_id: RequestID = None, protocol: Protocol | None = None,
    ) -> ErrorPage:
        return read_errors(collector, response, minutes, limit, request_id, protocol)


def _protocol(path):
    result = "http"
    endpoint = path.rsplit("/", 1)[-1]
    if endpoint in {"mcp", "a2a"}:
        result = endpoint
    elif "/v1/tasks" in path:
        result = "rest"
    return result


class ErrorLogsMiddleware:
    def __init__(self, app, collector):
        self.app = app
        self.collector = collector

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        incoming = Headers(scope=scope).get("x-request-id", "")
        request_id = incoming if TRACE_ID.fullmatch(incoming) else uuid4().hex
        context = _SCOPE.set((self.collector, _protocol(scope["path"]), request_id))
        status = None

        async def observed(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                MutableHeaders(scope=message)["x-umeko-request-id"] = request_id
            await send(message)

        try:
            await self.app(scope, receive, observed)
        except Exception as exc:
            failure_status = 500 if status is None else status if status >= 500 else None
            self.collector.record("exception", status=failure_status, error=exc)
            if status is None:
                # Emit only a generic error and the correlation ID before the outer
                # server middleware gets a chance to produce an uncorrelated 500.
                await JSONResponse({"detail": "Internal Server Error"}, status_code=500)(scope, receive, observed)
            raise
        else:
            if status is not None and 500 <= status < 600:
                self.collector.record("http_error", status=status)
        finally:
            _SCOPE.reset(context)
