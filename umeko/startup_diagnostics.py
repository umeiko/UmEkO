"""Bounded startup events that can be collected even if ASGI never starts."""
from __future__ import annotations

from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import hashlib
import hmac
import json
import logging
import os
import re
from threading import Lock
from uuid import uuid4

from . import __version__

PREFIX = "UMEKO_STARTUP "
_current = ContextVar("umeko_startup_journal", default=None)
_retry = ContextVar("umeko_startup_retry", default=False)
logger = logging.getLogger(__name__)
PROCESS_ID = uuid4().hex
_STAGES = frozenset({
    "settings", "database", "construct", "replica_schema", "replica_schema_probe",
    "data_volume", "skills_volume", "object_storage", "replica_lease", "scheduler", "monitor",
    "protocols", "lifespan", "cleanup", "managed",
})
_OUTCOMES = frozenset({"begin", "ok", "failed", "ready", "stopped"})
_CODES = frozenset({
    "unexpected_error", "database_unavailable", "filesystem_error", "cleanup_failed",
    "marker_missing", "marker_invalid", "path_mismatch", "marker_mismatch",
    "registration_missing", "live_leases", "unsafe_rebind",
    "storage_mode_mismatch", "object_storage_unavailable",
})
_FIELDS = ("replica_volumes_exists", "database_alias", "schema_alias", "search_path_alias")
_ALIAS = re.compile(r"[a-f0-9]{16}")
_INSTANCE = re.compile(r"[a-f0-9]{32}")
_SQLSTATE = re.compile(r"[0-9A-Z]{5}")


class StartupFailure(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class StartupCleanupFailed(RuntimeError):
    pass


class StartupJournal:
    def __init__(self, instance_id=None):
        self.instance_id = instance_id or PROCESS_ID
        self._events = deque(maxlen=128)
        self._lock = Lock()

    @contextmanager
    def activate(self, *, retry=False):
        token = _current.set(self)
        retry_token = _retry.set(retry)
        try:
            yield
        finally:
            _retry.reset(retry_token)
            _current.reset(token)

    def record(self, stage, outcome, **fields):
        event = _safe_event({
            "at": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "instance_id": self.instance_id, "version": __version__,
            "stage": stage, "outcome": outcome, "retry": is_retry(),
            "revision": os.getenv("UMEKO_BUILD_REVISION"), **fields,
        })
        if event is None:
            return
        with self._lock:
            self._events.append(event)
        logger.log(logging.WARNING if outcome == "failed" else logging.INFO,
                   "%s%s", PREFIX, json.dumps(event, separators=(",", ":")))

    def snapshot(self):
        with self._lock:
            return {"format": 1, "instance_id": self.instance_id,
                    "events": [dict(event) for event in self._events]}


def _safe_event(data):
    if not isinstance(data, dict):
        return None
    stage, outcome = data.get("stage"), data.get("outcome")
    if not isinstance(stage, str) or stage not in _STAGES:
        return None
    if not isinstance(outcome, str) or outcome not in _OUTCOMES:
        return None
    instance, version, at = (data.get(key) for key in ("instance_id", "version", "at"))
    if not isinstance(instance, str) or not _INSTANCE.fullmatch(instance):
        return None
    if not isinstance(version, str) or not re.fullmatch(r"[0-9][A-Za-z0-9.+-]{0,39}", version):
        return None
    if not isinstance(at, str) or not re.fullmatch(r"[0-9T:Z.+-]{20,35}", at):
        return None
    event = dict(at=at, instance_id=instance, version=version, stage=stage, outcome=outcome)
    revision = data.get("revision")
    if isinstance(revision, str) and re.fullmatch(r"[a-f0-9]{7,64}", revision):
        event["revision"] = revision
    if type(data.get("retry")) is bool:
        event["retry"] = data["retry"]
    code, sqlstate = data.get("code"), data.get("sqlstate")
    if isinstance(code, str) and code in _CODES:
        event["code"] = code
    if isinstance(sqlstate, str) and _SQLSTATE.fullmatch(sqlstate):
        event["sqlstate"] = sqlstate
    for field in _FIELDS:
        value = data.get(field)
        if field == "replica_volumes_exists" and type(value) is bool:
            event[field] = value
        elif field != "replica_volumes_exists" and isinstance(value, str) and _ALIAS.fullmatch(value):
            event[field] = value
    return event


def _failure_fields(exc):
    from .host.database import DatabaseUnavailable

    if isinstance(exc, StartupFailure):
        code = exc.code
    elif isinstance(exc, StartupCleanupFailed):
        code = "cleanup_failed"
    elif isinstance(exc, DatabaseUnavailable):
        code = "database_unavailable"
    elif isinstance(exc, OSError):
        code = "filesystem_error"
    else:
        code = "unexpected_error"
    fields = {"code": code}
    current = exc
    for _ in range(5):
        sqlstate = getattr(current, "sqlstate", None)
        if isinstance(sqlstate, str) and _SQLSTATE.fullmatch(sqlstate):
            fields["sqlstate"] = sqlstate
            break
        current = current.__cause__
        if current is None:
            break
    return fields


def is_retry():
    return _retry.get()


def current_journal():
    return _current.get()


@contextmanager
def startup_phase(stage, *, fields=None):
    journal = current_journal()
    if journal is not None:
        journal.record(stage, "begin")
    try:
        yield
    except Exception as exc:
        if journal is not None:
            journal.record(stage, "failed", **_failure_fields(exc))
        raise
    else:
        if journal is not None:
            journal.record(stage, "ok", **(fields or {}))



def record_replica_schema(db):
    journal = current_journal()
    if journal is None:
        return
    # Fixed catalog observations on the same connection and search path as the DDL.
    fields = {}
    with startup_phase("replica_schema_probe", fields=fields):
        row = db.execute(
            "SELECT current_database(), current_schema(), current_schemas(true), "
            "to_regclass('replica_volumes') IS NOT NULL"
        ).fetchone()
        fields["replica_volumes_exists"] = row[3]
        key = os.getenv("UMEKO_STARTUP_DIAGNOSTIC_KEY", "")
        if len(key) >= 32:
            for label, value in zip(("database", "schema", "search_path"), row[:3]):
                fields[label + "_alias"] = hmac.new(
                    key.encode(), json.dumps([label, value]).encode(), hashlib.sha256
                ).hexdigest()[:16]

def export_events(lines):
    """Copy only schema-validated startup events; never copy surrounding log lines."""
    events = deque(maxlen=512)
    for line in lines:
        _, marker, payload = line.partition(PREFIX)
        if not marker or len(payload) > 2048:
            continue
        try:
            event = _safe_event(json.loads(payload))
        except ValueError:
            continue
        if event is not None:
            events.append(event)
    return {"format": 1, "events": list(events)}


if __name__ == "__main__":
    import sys

    json.dump(export_events(sys.stdin), sys.stdout, indent=2)
    print()
