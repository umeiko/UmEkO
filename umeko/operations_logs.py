"""Bounded, structured error telemetry shared through a private OBS prefix."""
from __future__ import annotations

from collections import deque
from contextvars import ContextVar
from io import BytesIO
import json
import logging
import os
import re
import threading
import time
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, Field

from umeko.host.obs_checkpoints import CheckpointError, ObsObjects

RETENTION_SECONDS = 7200
FLUSH_SECONDS = 30
PREFIX = "logs/"
_MAX_CLOCK = 9_999_999_999
_BATCH_LIMIT = 96
_BYTES_LIMIT = 512 * 1024
_PAGE_LIMIT = 32
_MAX_PAGES = 6
_ID = r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}"
_NAME = r"[A-Za-z_][A-Za-z0-9_.]{0,119}"
_KEY = re.compile(r"logs/([0-9]{10})-([a-f0-9]{32})\.json\Z")
_REQUEST_ID = re.compile(_ID)
TRACE_ID = re.compile(r"[a-f0-9]{16,64}|[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", re.I)
_REVISION = re.compile(r"[a-f0-9]{7,64}", re.I)
_SYMBOL = re.compile(_NAME)
_SCOPE = ContextVar("umeko_error_request", default=None)
log = logging.getLogger("umeko.operations_logs")
_LIBRARY_LOGGERS = ("umeko", "mcp", "a2a")


class Frame(BaseModel):
    module: Annotated[str, Field(pattern="^" + _NAME + "$")]
    function: Annotated[str, Field(pattern="^" + _NAME + "$")]
    line: Annotated[int, Field(ge=1, le=10_000_000)]


class ErrorEvent(BaseModel):
    timestamp: Annotated[int, Field(ge=0, le=_MAX_CLOCK)]
    worker: Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]
    pid: Annotated[int, Field(ge=1)]
    instance: Annotated[str, Field(pattern="^" + _ID + "$")] | None = None
    revision: Annotated[str, Field(pattern=r"^[a-fA-F0-9]{7,64}$")] | None = None
    request_id: Annotated[str, Field(pattern="^" + _ID + "$")] | None = None
    protocol: Literal["mcp", "a2a", "rest", "http", "background"] = "background"
    status: Annotated[int, Field(ge=500, le=599)] | None = None
    kind: Literal["http_error", "exception", "log", "mcp_lifespan_missing"]
    logger: Annotated[str, Field(pattern="^" + _NAME + "$")] | None = None
    exception: Annotated[str, Field(pattern="^" + _NAME + "$")] | None = None
    frames: Annotated[list[Frame], Field(max_length=12)]


class ErrorPage(BaseModel):
    retention_seconds: int = RETENTION_SECONDS
    events: list[ErrorEvent]
    partial: bool = False


def _stack(error):
    exc_type = None
    frames = deque(maxlen=12)
    if error is not None:
        type_name = type(error).__name__
        if _SYMBOL.fullmatch(type_name):
            exc_type = type_name
        trace = error.__traceback__
        while trace is not None:
            frame = trace.tb_frame
            module = frame.f_globals.get("__name__", "")
            function = frame.f_code.co_name
            if isinstance(module, str) and _SYMBOL.fullmatch(module) and 1 <= trace.tb_lineno <= 10_000_000:
                frames.append(Frame(module=module, function=function if _SYMBOL.fullmatch(function) else "_",
                                    line=trace.tb_lineno))
            trace = trace.tb_next
    return exc_type, list(frames)


def _marker(timestamp):
    return f"{PREFIX}{_MAX_CLOCK - timestamp:010d}-"


class OpsObjects(ObsObjects):
    """List and delete only the reserved log namespace, never checkpoint objects."""

    def page(self, marker):
        prefix = f"{self.prefix}/"
        result = self.client.listObjects(
            self.bucket, prefix=prefix + PREFIX, marker=prefix + marker if marker else None, max_keys=_PAGE_LIMIT,
        )
        self._ok(result, "log list")
        names = [item.key.removeprefix(prefix) for item in result.body.contents or []
                 if item.key.startswith(prefix + PREFIX)]
        next_marker = result.body.next_marker or (prefix + names[-1] if names else None)
        return names, next_marker.removeprefix(prefix) if result.body.is_truncated and next_marker else None

    def remove_log(self, key):
        if not _KEY.fullmatch(key):
            raise ValueError("Invalid log object name")
        self._ok(self.client.deleteObject(self.bucket, f"{self.prefix}/{key}"), "log rotation")

    def write_log(self, key, payload):
        self._ok(self.client.putContent(self.bucket, f"{self.prefix}/{key}", content=payload), "log upload")


class ErrorHandler(logging.Handler):
    def __init__(self, collector):
        super().__init__(level=logging.ERROR)
        self.collector = collector

    def emit(self, record):
        # Never serialize the logging message, exception text, request data, or log arguments.
        if record.name == log.name:
            return
        context = _SCOPE.get()
        if context is not None and context[0] is not self.collector:
            return
        error = record.exc_info[1] if isinstance(record.exc_info, tuple) else None
        self.collector.record("log", error=error, logger_name=record.name)


class OperationsLogs:
    """One collector per server app/worker. No OBS call on the request error path."""

    def __init__(self, objects, *, clock=time.time):
        self.objects = objects
        self.clock = clock
        self._queue = deque(maxlen=512)
        self._lock = threading.Lock()
        self._read_lock = threading.Lock()
        self._thread = None
        self._stop = threading.Event()
        self._batch = None
        self._pid = None
        self._worker = None
        self._handler = ErrorHandler(self)
        self._attached = False
        label = os.getenv("UMEKO_OPS_LOG_INSTANCE", "")
        self.instance = label if _REQUEST_ID.fullmatch(label) else None
        revision = os.getenv("UMEKO_BUILD_REVISION", "")
        self.revision = revision if _REVISION.fullmatch(revision) else None

    @classmethod
    def from_environment(cls):
        flag = os.getenv("UMEKO_OPS_LOGS", "").strip().lower()
        collector = None
        if flag in {"true", "1"}:
            try:
                collector = cls(OpsObjects.configured(
                    timeout=3, retries=0, bucket=os.getenv("UMEKO_OPS_OBS_BUCKET", "").strip(),
                    prefix=os.getenv("UMEKO_OPS_OBS_PREFIX", "").strip(),
                ))
            except (OSError, ValueError):
                log.warning("Operations logs unavailable: check OBS configuration")
        elif flag not in {"", "false", "0"}:
            log.warning("Operations logs unavailable: invalid enable flag")
        return collector

    def start(self):
        with self._lock:
            self._ensure_worker()
            if not self._attached:
                for name in _LIBRARY_LOGGERS:
                    logging.getLogger(name).addHandler(self._handler)
                self._attached = True

    def _ensure_worker(self):
        pid = os.getpid()
        if self._pid != pid:
            self._pid, self._worker = pid, uuid4().hex
        if self._thread is None and not self._stop.is_set():
            self._thread = threading.Thread(target=self._run, daemon=True, name="umeko-ops-logs")
            self._thread.start()

    def stop(self):
        if self._attached:
            for name in _LIBRARY_LOGGERS:
                logging.getLogger(name).removeHandler(self._handler)
            self._attached = False
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=4)

    def record(self, kind, *, error=None, status=None, logger_name=None):
        exception, frames = _stack(error)
        source = logger_name if logger_name and _SYMBOL.fullmatch(logger_name) else None
        if type(error) is RuntimeError and error.args == ("Task group is not initialized. Make sure to use run().",):
            kind = "mcp_lifespan_missing"
        context = _SCOPE.get()
        protocol, request_id = context[1:] if context is not None else ("background", None)
        with self._lock:
            if not self._stop.is_set():
                self._ensure_worker()
                self._queue.append(ErrorEvent(
                    timestamp=int(self.clock()), pid=self._pid, worker=self._worker,
                    instance=self.instance, revision=self.revision, request_id=request_id, protocol=protocol,
                    status=status, kind=kind, logger=source, exception=exception, frames=frames,
                ))

    def _run(self):
        while not self._stop.wait(FLUSH_SECONDS):
            self._cycle()
        self._cycle(final=True)

    def _cycle(self, *, final=False):
        try:
            self.flush()
        except Exception:
            log.warning("Operations log upload failed; will retry while events remain in retention")
        if not final:
            try:
                self.rotate()
            except Exception:
                log.warning("Operations log rotation failed")

    def flush(self):
        cutoff = int(self.clock()) - RETENTION_SECONDS
        if self._batch is not None and self._batch[2] <= cutoff:
            self._batch = None
        if self._batch is None:
            with self._lock:
                events = [self._queue.popleft() for _ in range(min(_BATCH_LIMIT, len(self._queue)))]
            events = [event for event in events if event.timestamp > cutoff]
            if events:
                newest = max(event.timestamp for event in events)
                data = json.dumps([event.model_dump() for event in events], separators=(",", ":")).encode("ascii")
                if len(data) > _BYTES_LIMIT:
                    raise ValueError("Operations log batch exceeds size limit")
                self._batch = (_marker(newest) + uuid4().hex + ".json", data, newest)
        if self._batch is not None:
            self.objects.write_log(*self._batch[:2])
            self._batch = None

    def rotate(self):
        cutoff = max(0, int(self.clock()) - RETENTION_SECONDS)
        names, _ = self.objects.page(_marker(cutoff))
        for name in names:
            match = _KEY.fullmatch(name)
            if match and _MAX_CLOCK - int(match[1]) <= cutoff:
                self.objects.remove_log(name)

    def _read_events(self, key):
        with BytesIO() as output:
            self.objects.read(key, output, _BYTES_LIMIT)
            payload = json.loads(output.getvalue())
        if not isinstance(payload, list) or len(payload) > _BATCH_LIMIT:
            raise ValueError("Invalid operations log batch")
        return [ErrorEvent.model_validate(item) for item in payload]

    def query(self, *, minutes=15, limit=50, request_id=None, protocol=None):
        if not self._read_lock.acquire(blocking=False):
            raise CheckpointError("Operations log query already in progress")
        try:
            return self._query(minutes, limit, request_id, protocol)
        finally:
            self._read_lock.release()

    def _query(self, minutes, limit, request_id, protocol):
        cutoff = max(0, int(self.clock()) - min(minutes * 60, RETENTION_SECONDS))
        marker, events, partial = None, [], False
        reads = failures = 0
        done = False
        deadline = time.monotonic() + 5
        for _ in range(_MAX_PAGES):
            names, marker = self.objects.page(marker)
            for key in names:
                match = _KEY.fullmatch(key)
                if not match:
                    continue
                if _MAX_CLOCK - int(match[1]) <= cutoff:
                    marker, done = None, True
                    break
                if reads >= 24 or time.monotonic() >= deadline:
                    partial, done = True, True
                    break
                reads += 1
                try:
                    batch = self._read_events(key)
                except (ValueError, CheckpointError):
                    failures += 1
                    continue
                events.extend(event for event in batch if event.timestamp > cutoff
                              and (protocol is None or protocol == event.protocol)
                              and (request_id is None or request_id == event.request_id))
            if done or marker is None or time.monotonic() >= deadline:
                break
        if reads and failures == reads:
            raise CheckpointError("No operations log batch could be read")
        return _result(events, limit, partial or failures > 0 or marker is not None)


def _result(events, limit, partial):
    events.sort(key=lambda entry: entry.timestamp, reverse=True)
    return ErrorPage(events=events[:limit], partial=partial or len(events) > limit)
