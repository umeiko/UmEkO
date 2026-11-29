"""Experimental workspace persistence. Not wired into production sessions."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import io
import json
from pathlib import PureWindowsPath
import re
from types import MappingProxyType
from typing import Mapping, Protocol

ROOTS = ("workspace", "attachments", "generate")
MAX_BYTES = 32 * 1024 * 1024
MAX_FILE = 8 * 1024 * 1024
MAX_ENTRIES = 256
_TOKEN = re.compile(r"[a-f0-9]{32}")
_SHA = re.compile(r"[a-f0-9]{64}")
Entry = bytes | None  # None represents a directory; empty files are b"".


class WorkspaceConflict(RuntimeError):
    """Another instance advanced the workspace revision."""


class WorkspaceLimit(ValueError):
    """Workspace snapshot exceeds the experiment's portability limits."""


class BlobStore(Protocol):
    namespace: str

    def put(self, key: str, body: bytes) -> None: ...
    def get(self, key: str, size: int) -> bytes: ...


class ObsBlobs:
    """Adapter for a caller-provided Huawei OBS SDK client and an existing bucket."""

    def __init__(self, client, bucket: str, *, prefix: str = "umeko-experimental", namespace: str):
        if not bucket or not namespace or not re.fullmatch(r"[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*", prefix):
            raise ValueError("OBS bucket, prefix and a stable deployment namespace are required")
        self._client, self._bucket, self._prefix = client, bucket, prefix
        self.namespace = hashlib.sha256(f"{namespace}\0{bucket}\0{prefix}".encode()).hexdigest()

    def put(self, key, body):
        # BytesIO preserves the exact payload, including non-UTF-8 content.
        response = self._client.putContent(self._bucket, f"{self._prefix}/{key}", io.BytesIO(body))
        if not 200 <= response.status < 300:
            raise OSError("OBS workspace write failed")

    def get(self, key, size):
        response = self._client.getObject(self._bucket, f"{self._prefix}/{key}", loadStreamInMemory=False)
        if not 200 <= response.status < 300:
            raise OSError("OBS workspace read failed")
        stream = response.body.response
        try:
            data = bytearray()
            while len(data) <= size:
                chunk = stream.read(min(64 * 1024, size + 1 - len(data)))
                if not chunk:
                    break
                data.extend(chunk)
            return bytes(data)
        finally:
            stream.close()


class S3Blobs:
    """Optional adapter for a caller-owned S3-compatible client (MinIO in the lab)."""

    def __init__(self, client, bucket, *, namespace, prefix="umeko-experimental"):
        if not bucket or not namespace or not re.fullmatch(r"[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*", prefix):
            raise ValueError("bucket, prefix and deployment namespace are required")
        self._client, self._bucket, self._prefix = client, bucket, prefix
        self.namespace = hashlib.sha256(f"{namespace}\0{bucket}\0{prefix}".encode()).hexdigest()

    def put(self, key, body):
        result = self._client.put_object(Bucket=self._bucket, Key=f"{self._prefix}/{key}", Body=body)
        if not 200 <= result["ResponseMetadata"]["HTTPStatusCode"] < 300:
            raise OSError("对象存储写入失败")

    def get(self, key, size):
        result = self._client.get_object(Bucket=self._bucket, Key=f"{self._prefix}/{key}")
        stream = result["Body"]
        try:
            return stream.read(size + 1)
        finally:
            stream.close()

def check_path(name: str, *, root_ok: bool = True) -> str:
    parts = name.split("/")
    if (len(name) > 512 or len(parts) > 24 or parts[0] not in ROOTS
            or not root_ok and len(parts) == 1
            or any(not part or part in {".", ".."} or part != part.rstrip(" .")
                   or PureWindowsPath(part).is_reserved() or any(ord(ch) < 32 or ch in '\\:*?"<>|' for ch in part)
                   for part in parts)):
        raise ValueError("工作区仅接受合法的会话相对路径")
    return name


def _validate(entries):
    if len(entries) > MAX_ENTRIES:
        raise WorkspaceLimit("虚拟工作区文件或目录数量超过实验限制")
    if any(root not in entries or entries[root] is not None for root in ROOTS):
        raise ValueError("工作区根目录缺失")
    size = 0
    folded = set()
    for name, body in entries.items():
        check_path(name)
        if name.casefold() in folded:
            raise ValueError("不允许仅大小写不同的路径")
        folded.add(name.casefold())
        parent, _, _ = name.rpartition("/")
        if parent and (parent not in entries or entries[parent] is not None):
            raise ValueError("工作区父目录缺失")
        if body is not None:
            if not isinstance(body, bytes) or len(body) > MAX_FILE:
                raise WorkspaceLimit("虚拟工作区单文件超过实验限制")
            size += len(body)
    if size > MAX_BYTES:
        raise WorkspaceLimit("虚拟工作区总大小超过实验限制")


@dataclass(frozen=True)
class Snapshot:
    workspace_id: str
    revision: int
    entries: Mapping[str, Entry]


@dataclass(frozen=True)
class WorkspaceLease:
    workspace_id: str
    owner: str
    epoch: int


class DatabaseWorkspace:
    """SQL stores the authoritative manifest; payloads may be stored in OBS."""

    def __init__(self, database, workspace_id: str, *, blobs: BlobStore | None = None, create=True):
        if not _TOKEN.fullmatch(workspace_id):
            raise ValueError("workspace_id must be a server-assigned UUID hex")
        self.database, self.workspace_id, self.blobs = database, workspace_id, blobs
        self.storage_id = "sql" if blobs is None else "obs:" + blobs.namespace
        if not create:
            return
        with database.connect() as db:
            db.lock_schema()
            binary = "BYTEA" if db.postgres else "BLOB"
            db.execute("""CREATE TABLE IF NOT EXISTS experimental_workspaces (
                workspace_id TEXT PRIMARY KEY, revision BIGINT NOT NULL,
                storage_id TEXT NOT NULL, manifest TEXT NOT NULL)""")
            db.execute(f"""CREATE TABLE IF NOT EXISTS experimental_workspace_objects (
                workspace_id TEXT NOT NULL, digest TEXT NOT NULL, body {binary} NOT NULL,
                PRIMARY KEY (workspace_id, digest))""")
            db.execute("""CREATE TABLE IF NOT EXISTS experimental_workspace_leases (
                workspace_id TEXT PRIMARY KEY REFERENCES experimental_workspaces(workspace_id),
                epoch BIGINT NOT NULL, owner TEXT, expires_at BIGINT NOT NULL)""")
            db.execute("""INSERT INTO experimental_workspaces VALUES (?,0,?,?)
                         ON CONFLICT(workspace_id) DO NOTHING""",
                       (workspace_id, self.storage_id, json.dumps(dict.fromkeys(ROOTS))))
            self._row(db)

    def _row(self, db):
        row = db.execute("SELECT revision,storage_id,manifest FROM experimental_workspaces WHERE workspace_id=?",
                         (self.workspace_id,)).fetchone()
        if row is None or row["storage_id"] != self.storage_id:
            raise ValueError("虚拟工作区不存在或存储配置不一致")
        return row

    def _key(self, digest):
        return f"{self.workspace_id}/{digest}"

    @staticmethod
    def _clock(db):
        return ("CAST(EXTRACT(EPOCH FROM clock_timestamp()) AS BIGINT)" if db.postgres
                else "CAST(strftime('%s','now') AS INTEGER)")

    @staticmethod
    def _ttl(seconds):
        if type(seconds) is not int or not 1 <= seconds <= 3600:
            raise ValueError("workspace lease timeout must be 1–3600 seconds")
        return seconds

    def acquire(self, owner: str, seconds: int = 30) -> WorkspaceLease:
        """Reserve a workspace for one worker; reacquisition always advances the epoch."""
        if not isinstance(owner, str) or not _TOKEN.fullmatch(owner):
            raise ValueError("owner must be a server-assigned UUID hex")
        seconds = self._ttl(seconds)
        with self.database.connect() as db:
            db.begin_write()
            self._row(db)
            db.execute("INSERT INTO experimental_workspace_leases VALUES (?,0,NULL,0) "
                       "ON CONFLICT(workspace_id) DO NOTHING", (self.workspace_id,))
            clock = self._clock(db)
            row = db.execute(
                f"UPDATE experimental_workspace_leases SET owner=?,epoch=epoch+1,expires_at={clock}+? "
                f"WHERE workspace_id=? AND expires_at<={clock} RETURNING epoch",
                (owner, seconds, self.workspace_id)).fetchone()
            if row is None:
                raise WorkspaceConflict("工作区还有存活的执行实例")
        return WorkspaceLease(self.workspace_id, owner, row["epoch"])

    def renew(self, lease: WorkspaceLease, seconds: int = 30):
        if lease.workspace_id != self.workspace_id:
            raise ValueError("执行租约不属于当前工作区")
        seconds = self._ttl(seconds)
        with self.database.connect() as db:
            db.begin_write()
            clock = self._clock(db)
            changed = db.execute(
                f"UPDATE experimental_workspace_leases SET expires_at={clock}+? "
                f"WHERE workspace_id=? AND owner=? AND epoch=? AND expires_at>{clock}",
                (seconds, self.workspace_id, lease.owner, lease.epoch))
            if changed.rowcount != 1:
                raise WorkspaceConflict("执行租约已失效，不能续期")

    def release(self, lease: WorkspaceLease):
        if lease.workspace_id != self.workspace_id:
            raise ValueError("执行租约不属于当前工作区")
        with self.database.connect() as db:
            db.begin_write()
            db.execute("UPDATE experimental_workspace_leases SET owner=NULL,expires_at=0 "
                       "WHERE workspace_id=? AND owner=? AND epoch=?",
                       (self.workspace_id, lease.owner, lease.epoch))
    def snapshot(self):
        with self.database.connect() as db:
            row = self._row(db)
            revision, manifest = row["revision"], json.loads(row["manifest"])
            if len(manifest) > MAX_ENTRIES:
                raise WorkspaceLimit("虚拟工作区条目超过实验限制")
            entries, bodies, total = {}, {}, 0
            for name, item in manifest.items():
                check_path(name)
                if item is None:
                    entries[name] = None
                    continue
                digest, size = item
                if not isinstance(size, int) or not 0 <= size <= MAX_FILE or not _SHA.fullmatch(digest):
                    raise OSError("工作区文件元数据无效")
                total += size
                if total > MAX_BYTES:
                    raise WorkspaceLimit("虚拟工作区总大小超过实验限制")
                if digest not in bodies:
                    if self.blobs is not None:
                        body = self.blobs.get(self._key(digest), size)
                    else:
                        result = db.execute(
                            "SELECT body FROM experimental_workspace_objects WHERE workspace_id=? AND digest=?",
                            (self.workspace_id, digest)).fetchone()
                        if result is None:
                            raise OSError("工作区文件内容缺失")
                        body = bytes(result["body"])
                    if not isinstance(body, bytes) or len(body) != size or hashlib.sha256(body).hexdigest() != digest:
                        raise OSError("工作区文件内容校验失败")
                    bodies[digest] = body
                if len(bodies[digest]) != size:
                    raise OSError("工作区文件大小不一致")
                entries[name] = bodies[digest]
        _validate(entries)
        return Snapshot(self.workspace_id, revision, MappingProxyType(entries))

    def commit(self, base: Snapshot, entries: Mapping[str, Entry], *, lease: WorkspaceLease | None = None) -> int:
        if base.workspace_id != self.workspace_id or (lease is not None and lease.workspace_id != self.workspace_id):
            raise ValueError("快照不属于当前工作区")
        _validate(entries)
        if entries == base.entries:
            return base.revision
        known = {hashlib.sha256(body).hexdigest() for body in base.entries.values() if body is not None}
        manifest, uploads = {}, {}
        for name, body in entries.items():
            if body is None:
                manifest[name] = None
            else:
                digest = hashlib.sha256(body).hexdigest()
                manifest[name] = [digest, len(body)]
                if digest not in known:
                    uploads[digest] = body
        # Publish immutable objects first; only a committed manifest makes them visible.
        # An upload or CAS failure can leave unreferenced objects, never a partial tree.
        if self.blobs is not None:
            for digest, body in uploads.items():
                self.blobs.put(self._key(digest), body)
        with self.database.connect() as db:
            # Serialize publication with lease acquisition/release. Otherwise an
            # UPDATE of the manifest could race a separate lease-row transaction.
            db.begin_write()
            if lease is None:
                allowed = db.execute("SELECT 1 FROM experimental_workspace_leases WHERE workspace_id=?",
                                     (self.workspace_id,)).fetchone() is None
            else:
                allowed = db.execute(
                    "SELECT 1 FROM experimental_workspace_leases WHERE workspace_id=? AND owner=? "
                    f"AND epoch=? AND expires_at>{self._clock(db)}",
                    (self.workspace_id, lease.owner, lease.epoch)).fetchone() is not None
            if not allowed:
                raise WorkspaceConflict("执行租约已失效或工作区需要租约，不能提交")
            changed = db.execute(
                "UPDATE experimental_workspaces SET revision=revision+1, manifest=? "
                "WHERE workspace_id=? AND revision=? AND storage_id=?",
                (json.dumps(manifest, ensure_ascii=True), self.workspace_id, base.revision, self.storage_id))
            if changed.rowcount != 1:
                raise WorkspaceConflict("工作区已被其他实例更新，请重新读取后重试")
            if self.blobs is None:
                for digest, body in uploads.items():
                    db.execute("INSERT INTO experimental_workspace_objects VALUES (?,?,?) "
                               "ON CONFLICT(workspace_id,digest) DO NOTHING",
                               (self.workspace_id, digest, body))
        return base.revision + 1

    def put_file(self, name: str, body: bytes, *, lease=None):
        check_path(name, root_ok=False)
        base = self.snapshot()
        entries = dict(base.entries)
        if name in entries and entries[name] is None:
            raise IsADirectoryError(name)
        parent, _, _ = name.rpartition("/")
        levels = parent.split("/")
        for i in range(1, len(levels) + 1):
            entries.setdefault("/".join(levels[:i]), None)
        entries[name] = body
        return self.commit(base, entries, lease=lease)

    def read_file(self, name: str) -> bytes:
        check_path(name, root_ok=False)
        entries = self.snapshot().entries
        if name not in entries:
            raise FileNotFoundError(name)
        body = entries[name]
        if body is None:
            raise IsADirectoryError(name)
        return body


def capture_projection(root, should_cancel=None):
    """Collect file bytes only from the approved task/agent roots."""
    import os
    from pathlib import Path
    from ..cancellation import raise_if_cancelled
    from ..file_operations import is_link

    root = Path(root).resolve()
    entries, total = {}, 0
    for name in ROOTS:
        start = root / name
        if is_link(start) or not start.is_dir():
            raise ValueError("工作区根目录必须为普通目录")
        entries[name] = None
        for folder, dirs, files in os.walk(start, followlinks=False):
            for leaf in dirs + files:
                raise_if_cancelled(should_cancel)
                path = Path(folder) / leaf
                relative = check_path(path.relative_to(root).as_posix())
                if is_link(path) or not (path.is_file() or path.is_dir()):
                    raise ValueError("不允许链接或特殊文件")
                if len(entries) >= MAX_ENTRIES:
                    raise WorkspaceLimit("虚拟工作区文件或目录数量超过实验限制")
                if path.is_dir():
                    entries[relative] = None
                    continue
                with path.open("rb") as stream:
                    data = stream.read(min(MAX_FILE, MAX_BYTES - total) + 1)
                total += len(data)
                if len(data) > MAX_FILE or total > MAX_BYTES:
                    raise WorkspaceLimit("虚拟工作区文件大小超过实验限制")
                entries[relative] = data
    return entries


class VirtualTaskCheckpoint:
    """Single-worker pilot: save one successful A2A/MCP task projection."""

    def __init__(self, database, *, blobs=None):
        self.database, self.blobs = database, blobs

    def workspace(self, task_id, *, create=True):
        if not task_id.startswith("task_"):
            raise ValueError("非法实验任务标识")
        return DatabaseWorkspace(self.database, task_id.removeprefix("task_"), blobs=self.blobs, create=create)

    def stage_inputs(self, task_id, contents):
        workspace = self.workspace(task_id)
        base = workspace.snapshot()
        entries = dict(base.entries)
        if contents:
            entries["attachments/.pending"] = None
        for index, body in enumerate(contents):
            entries[f"attachments/.pending/{index}"] = body
        workspace.commit(base, entries)

    def input_bodies(self, task_id, details):
        snapshot = self.workspace(task_id, create=False).snapshot()
        result = []
        for index, item in enumerate(details):
            data = snapshot.entries.get(f"attachments/.pending/{index}")
            if data is None or len(data) != item["size"] or hashlib.sha256(data).hexdigest() != item["sha256"]:
                raise OSError("任务输入的虚拟工作区校验失败")
            result.append(data)
        return result
    def __call__(self, task_id, root):
        entries = capture_projection(root)
        workspace = self.workspace(task_id)
        return workspace.commit(workspace.snapshot(), entries)


def configured_checkpoint(store):
    """Read the optional server-only workspace configuration after dotenv loading."""
    import os
    from urllib.parse import urlsplit

    backend = os.environ.get("UMEKO_TASK_WORKSPACE_BACKEND", "disk").strip().lower()
    if backend == "disk":
        return None
    if backend == "sql":
        return VirtualTaskCheckpoint(store)
    if backend != "obs":
        raise ValueError("UMEKO_TASK_WORKSPACE_BACKEND must be disk, sql or obs")

    def required(suffix):
        key = "UMEKO_OBS_" + suffix
        value = os.environ.get(key, "").strip()
        if not value:
            raise ValueError(f"{key} is required for the obs backend")
        return value

    endpoint = required("ENDPOINT")
    parsed = urlsplit(endpoint)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
        raise ValueError("UMEKO_OBS_ENDPOINT must be an HTTPS service origin")
    bucket, namespace = required("BUCKET"), required("NAMESPACE")
    access_key, secret_key = required("ACCESS_KEY_ID"), required("SECRET_ACCESS_KEY")
    try:
        from obs import ObsClient
    except ImportError:
        raise RuntimeError("The obs backend requires esdk-obs-python") from None
    ca_file = os.environ.get("UMEKO_OBS_CA_FILE", "").strip()
    if ca_file:
        from pathlib import Path
        if not Path(ca_file).is_file():
            raise ValueError("UMEKO_OBS_CA_FILE must point to an existing PEM file")
    client = ObsClient(
        access_key_id=access_key, secret_access_key=secret_key, server=endpoint,
        security_token=os.environ.get("UMEKO_OBS_SECURITY_TOKEN") or None, ssl_verify=ca_file or True,
    )
    return VirtualTaskCheckpoint(store, blobs=ObsBlobs(
        client, bucket, prefix=os.environ.get("UMEKO_OBS_PREFIX", "umeko-experimental"),
        namespace=f"{endpoint.rstrip('/').lower()}:{namespace}",
    ))
