"""OBS checkpoint primitives for instance-local execution (not a filesystem)."""
from __future__ import annotations

from contextlib import closing, nullcontext
from dataclasses import dataclass
import hashlib
from io import BytesIO
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import tempfile
import uuid
from typing import BinaryIO, Protocol
from urllib.parse import urlsplit
import zipfile


class CheckpointError(RuntimeError):
    """A checkpoint could not be saved or safely made available."""


class CheckpointConflict(CheckpointError):
    """Another writer published a newer checkpoint."""


class Objects(Protocol):
    def check(self) -> None: ...
    def put(self, key: str, source: Path) -> None: ...
    def read(self, key: str, target: BinaryIO, limit: int) -> None: ...


@dataclass(frozen=True)
class Revision:
    number: int
    digest: str
    size: int


_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}\Z")
_SHA = re.compile(r"[a-f0-9]{64}\Z")
_ALLOWED = frozenset({"workspace", "attachments", "generate", "client", "skill_trust"})
_WINDOWS_RESERVED = re.compile(r"(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\..*)?\Z", re.I)
_MAX_ENTRY_BYTES = 64 * 1024**2
_MAX_TOTAL_BYTES = 256 * 1024**2
_MAX_ARCHIVE_BYTES = _MAX_TOTAL_BYTES + 4 * 1024**2
_MAX_ENTRIES = 4096


def _name(raw: str) -> PurePosixPath:
    parts = raw.split("/")
    if (parts[0] not in _ALLOWED or len(parts) > 32 or len(raw.encode("utf-8")) > 1024
            or any(not p or p in {".", ".."} or p.endswith((" ", "."))
                   or _WINDOWS_RESERVED.fullmatch(p)
                   or any(c in '\\:<>"|?*' or ord(c) < 32 for c in p)
                   for p in parts)):
        raise CheckpointError("Invalid workspace checkpoint path")
    return PurePosixPath(raw)


def _regular(path: Path) -> os.stat_result:
    info = path.lstat()
    if (stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
            or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))
            or stat.S_ISREG(info.st_mode) and info.st_nlink != 1):
        raise CheckpointError("Workspace checkpoint contains a link or special file")
    return info


def _copy_bounded(source, target, limit):
    total = 0
    while block := source.read(min(1024**2, limit - total + 1)):
        total += len(block)
        if total > limit:
            raise CheckpointError("Workspace checkpoint size limit exceeded")
        target.write(block)
    return total


def _digest(path: Path) -> str:
    value = hashlib.sha256()
    with path.open("rb") as source:
        while block := source.read(1024**2):
            value.update(block)
    return value.hexdigest()


def pack(roots: dict[str, Path], target: Path) -> None:
    total, count = 0, 0
    seen = set()
    pending = sorted(roots.items(), reverse=True)
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        while pending:
            raw, path = pending.pop()
            name = _name(raw).as_posix()
            info = _regular(path)
            count += 1
            if count > _MAX_ENTRIES or name.casefold() in seen:
                raise CheckpointError("Workspace checkpoint has too many or colliding paths")
            seen.add(name.casefold())
            # Fixed metadata: same paths and exact bytes produce the same digest.
            if stat.S_ISDIR(info.st_mode):
                archive.writestr(name + "/", b"")
                pending.extend((f"{name}/{child.name}", child)
                               for child in sorted(path.iterdir(), reverse=True))
                continue
            entry = zipfile.ZipInfo(name)
            entry.compress_type = zipfile.ZIP_DEFLATED
            with path.open("rb") as source, archive.open(entry, "w") as destination:
                total += _copy_bounded(source, destination, min(_MAX_ENTRY_BYTES, _MAX_TOTAL_BYTES - total))
    if target.stat().st_size > _MAX_ARCHIVE_BYTES:
        raise CheckpointError("Workspace checkpoint archive exceeds limit")


def unpack(source: Path, target: Path) -> None:
    """Restore into a fresh private directory; caller publishes it only on success."""
    target.mkdir(mode=0o700)
    seen, directories, total = set(), set(), 0
    try:
        with zipfile.ZipFile(source) as archive:
            if len(archive.infolist()) > _MAX_ENTRIES:
                raise CheckpointError("Workspace checkpoint has too many paths")
            for entry in archive.infolist():
                relative = _name(entry.orig_filename.removesuffix("/"))
                raw = relative.as_posix()
                folded = raw.casefold()
                if (folded in seen or len(relative.parts) > 1
                        and relative.parent.as_posix() not in directories):
                    raise CheckpointError("Workspace checkpoint has invalid directory ordering")
                seen.add(folded)
                mode = stat.S_IFMT(entry.external_attr >> 16)
                if mode not in (0, stat.S_IFDIR if entry.is_dir() else stat.S_IFREG):
                    raise CheckpointError("Workspace checkpoint contains an unsafe entry")
                destination = target.joinpath(*relative.parts)
                if entry.is_dir():
                    if entry.file_size:
                        raise CheckpointError("Workspace checkpoint directory contains bytes")
                    destination.mkdir()
                    directories.add(raw)
                else:
                    budget = min(_MAX_ENTRY_BYTES, _MAX_TOTAL_BYTES - total)
                    if entry.file_size > budget:
                        raise CheckpointError("Workspace checkpoint size limit exceeded")
                    with archive.open(entry) as body, destination.open("xb") as output:
                        actual = _copy_bounded(body, output, budget)
                    if actual != entry.file_size:
                        raise CheckpointError("Workspace checkpoint archive size mismatch")
                    total += actual
    except BaseException:
        shutil.rmtree(target)
        raise


class ObsObjects:
    """Native Huawei OBS adapter. Credentials never enter runtime tool settings."""

    def __init__(
        self, endpoint, bucket, prefix, access_key, secret_key, *, token=None, ca_file=None, timeout=20, retries=1,
    ):
        # Deployment settings sometimes supply a DNS name without a URL scheme.
        if endpoint and "://" not in endpoint:
            endpoint = "https://" + endpoint
        endpoint_parts = urlsplit(endpoint)
        if (endpoint_parts.scheme != "https" or not endpoint_parts.hostname
                or endpoint_parts.username or endpoint_parts.password
                or endpoint_parts.path not in ("", "/") or endpoint_parts.query or endpoint_parts.fragment):
            raise ValueError("OBS requires an HTTPS endpoint without path or credentials")
        if not bucket or not access_key or not secret_key or not prefix or any(
            not _TOKEN.fullmatch(segment) for segment in prefix.split("/")
        ):
            raise ValueError("OBS bucket, namespace and credentials are required")
        try:
            from obs import ObsClient
        except ImportError as exc:
            raise ValueError("Install umeko[obs] for OBS checkpoints") from exc
        self.client = ObsClient(access_key_id=access_key, secret_access_key=secret_key,
                                security_token=token, server=endpoint, ssl_verify=ca_file or True,
                                timeout=timeout, max_retry_count=retries)
        self.bucket, self.prefix = bucket, prefix
        # Credential rotation does not change the storage identity.
        self.namespace = hashlib.sha256(
            f"{endpoint_parts.netloc.lower()}\0{bucket}\0{prefix}".encode()
        ).hexdigest()

    @classmethod
    def from_environment(cls, settings):
        """Explicit beta switch; unrelated OBS environment variables do not activate it."""
        from umeko.startup_diagnostics import StartupFailure

        flag = os.getenv("UMEKO_EXPERIMENTAL_OBS_REPLICAS", "").strip().lower()
        if flag in {"", "false", "0"}:
            return None
        if flag not in {"true", "1"} or not settings.replica_mode or not settings.database_url:
            raise StartupFailure("storage_mode_mismatch", "OBS beta requires UMEKO_REPLICA_MODE=true and PostgreSQL")
        try:
            return cls.configured()
        except (OSError, ValueError) as exc:
            raise StartupFailure("object_storage_unavailable", "OBS beta configuration is incomplete or invalid") from exc

    @classmethod
    def configured(cls, *, timeout=20, retries=1, bucket=None, prefix=None):
        return cls(
            os.getenv("UMEKO_OBS_ENDPOINT", "").strip(), bucket or os.getenv("UMEKO_OBS_BUCKET", "").strip(),
            prefix or os.getenv("UMEKO_OBS_PREFIX", "").strip(), os.getenv("UMEKO_OBS_ACCESS_KEY_ID", ""),
            os.getenv("UMEKO_OBS_SECRET_ACCESS_KEY", ""), token=os.getenv("UMEKO_OBS_SECURITY_TOKEN") or None,
            ca_file=os.getenv("UMEKO_OBS_CA_FILE") or None, timeout=timeout, retries=retries,
        )

    @staticmethod
    def _ok(result, operation):
        if result is None or not 200 <= result.status < 300:
            raise CheckpointError(f"OBS {operation} failed")

    def check(self):
        # A successful HEAD only proves that the bucket exists. This mode must
        # also verify permissions on the actual private object namespace.
        key = "_health/" + uuid.uuid4().hex
        payload = os.urandom(32)
        with tempfile.TemporaryDirectory(prefix="umeko-obs-probe-") as directory:
            source = Path(directory) / "probe"
            source.write_bytes(payload)
            self.put(key, source)
            try:
                target = Path(directory) / "readback"
                with target.open("wb") as output:
                    self.read(key, output, len(payload))
                if target.read_bytes() != payload:
                    raise CheckpointError("OBS probe readback mismatch")
            finally:
                self._ok(self.client.deleteObject(self.bucket, f"{self.prefix}/{key}"), "probe cleanup")

    def put(self, key, source):
        self._ok(self.client.putFile(self.bucket, f"{self.prefix}/{key}", str(source)), "upload")

    def list_folder(self, folder, marker, limit):
        prefix = f"{self.prefix}/"
        result = self.client.listObjects(
            self.bucket, prefix=prefix + (f"{folder}/" if folder else ""),
            marker=prefix + marker if marker else None, max_keys=limit, delimiter="/",
        )
        self._ok(result, "list")
        return result.body

    def metadata(self, key):
        result = self.client.getObjectMetadata(self.bucket, f"{self.prefix}/{key}")
        self._ok(result, "metadata")
        return result.body

    def _stream(self, key, **options):
        result = self.client.getObject(self.bucket, f"{self.prefix}/{key}", loadStreamInMemory=False, **options)
        self._ok(result, "download")
        return result.body.response

    def read(self, key, target, limit):
        with closing(self._stream(key)) as stream:
            _copy_bounded(stream, target, limit)

    def read_prefix(self, key, limit):
        from obs import GetObjectHeader

        with closing(self._stream(key, headers=GetObjectHeader(range=f"0-{limit - 1}"))) as stream:
            return stream.read(limit)


class Checkpoints:
    """DB index of immutable bundles. Publication checks the live writer lease and expected revision."""

    def __init__(self, runtime, objects: Objects):
        self.runtime, self.store, self.objects = runtime, runtime.store, objects
        with self.store.connect() as db:
            db.lock_schema()
            db.execute("""
              CREATE TABLE IF NOT EXISTS replica_workspace_checkpoints(
                session_id TEXT PRIMARY KEY REFERENCES agent_sessions(id) ON DELETE CASCADE,
                revision BIGINT NOT NULL, digest TEXT NOT NULL, size BIGINT NOT NULL
              )
            """)

    @staticmethod
    def _key(session_id, digest):
        if not _TOKEN.fullmatch(session_id) or not _SHA.fullmatch(digest):
            raise CheckpointError("Invalid workspace checkpoint identifier")
        return f"sessions/{session_id}/{digest}.zip"

    def current(self, session_id, *, connection=None):
        with (self.store.connect() if connection is None else nullcontext(connection)) as db:
            row = db.execute("SELECT revision,digest,size FROM replica_workspace_checkpoints WHERE session_id=?",
                             (session_id,)).fetchone()
        return Revision(row["revision"], row["digest"], row["size"]) if row else None

    def prepare(self, session_id, expected: Revision | None, roots: dict[str, Path]) -> Revision:
        """Upload outside the SQL transaction; a failed transaction leaves no new pointer."""
        with tempfile.TemporaryDirectory(prefix="umeko-checkpoint-") as directory:
            archive = Path(directory) / "checkpoint.zip"
            pack(roots, archive)
            digest, size = _digest(archive), archive.stat().st_size
            if expected is None or (digest, size) != (expected.digest, expected.size):
                self.objects.put(self._key(session_id, digest), archive)
        return Revision(0 if expected is None else expected.number, digest, size)

    def commit(self, session_id, expected: Revision | None, prepared: Revision, *, connection=None) -> Revision:
        """Optionally publish in the same transaction as attachment or result metadata."""
        digest, size = prepared.digest, prepared.size
        self._key(session_id, digest)
        if not 0 < size <= _MAX_ARCHIVE_BYTES:
            raise CheckpointError("Invalid workspace checkpoint size")
        with (self.store.connect() if connection is None else nullcontext(connection)) as db:
            self.runtime.require_owner(db)
            if expected is None:
                row = db.execute("""
                    INSERT INTO replica_workspace_checkpoints VALUES(?,1,?,?)
                    ON CONFLICT(session_id) DO NOTHING RETURNING revision
                    """, (session_id, digest, size)).fetchone()
            else:
                advance = int((digest, size) != (expected.digest, expected.size))
                row = db.execute("""
                    UPDATE replica_workspace_checkpoints SET revision=revision+?,digest=?,size=?
                    WHERE session_id=? AND revision=? AND digest=? AND size=? RETURNING revision
                    """, (advance, digest, size, session_id, expected.number, expected.digest, expected.size)).fetchone()
            if row is None:
                raise CheckpointConflict("Workspace checkpoint changed; retry from the committed revision")
            return Revision(row[0], digest, size)

    def publish(self, session_id, expected: Revision | None, roots: dict[str, Path]) -> Revision:
        return self.commit(session_id, expected, self.prepare(session_id, expected, roots))

    def restore(self, session_id, revision: Revision, target: Path):
        if not 0 < revision.size <= _MAX_ARCHIVE_BYTES:
            raise CheckpointError("Invalid workspace checkpoint size")
        with tempfile.TemporaryDirectory(prefix="umeko-checkpoint-") as directory:
            archive = Path(directory) / "checkpoint.zip"
            with archive.open("wb") as output:
                self.objects.read(self._key(session_id, revision.digest), output, revision.size)
            if archive.stat().st_size != revision.size or _digest(archive) != revision.digest:
                raise CheckpointError("Workspace checkpoint failed its SHA-256 or size check")
            unpack(archive, target)


class TaskInputs:
    """Temporary immutable input bytes; workers use only the validated DB manifest."""

    def __init__(self, objects: Objects):
        self.objects = objects

    @staticmethod
    def _key(task_id, index, digest):
        if (not re.fullmatch(r"task_[a-f0-9]{32}", task_id) or not 0 <= index < 10
                or not _SHA.fullmatch(digest)):
            raise CheckpointError("Invalid staged task input identifier")
        return f"staging/{task_id}/{index}-{digest}"

    def store_inputs(self, task_id, contents):
        if not contents:
            return
        with tempfile.TemporaryDirectory(prefix="umeko-task-input-") as directory:
            source = Path(directory) / "input"
            for index, data in enumerate(contents):
                digest = hashlib.sha256(data).hexdigest()
                source.write_bytes(data)
                self.objects.put(self._key(task_id, index, digest), source)

    def read_input(self, task_id, index, digest, size):
        if not 0 <= size <= 20 * 1024**2:
            raise CheckpointError("Invalid staged task input size")
        target = BytesIO()
        self.objects.read(self._key(task_id, index, digest), target, size)
        data = target.getvalue()
        if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
            raise CheckpointError("Staged task input integrity check failed")
        return data


class SessionWorkspace:
    """Move committed snapshots into ordinary private execution paths.

    The host must hold its session guard and exclusively own the local copy
    while restoring. Read-only protocol requests use a separate projection.
    """

    _public = ("workspace", "attachments", "generate", "client")
    _all = (*_public, "skill_trust")

    def __init__(self, checkpoints: Checkpoints):
        self.checkpoints = checkpoints

    def prepare(self, session_id, expected, root: Path, trust: Path) -> Revision:
        roots = {name: root / name for name in self._public}
        roots["skill_trust"] = trust
        return self.checkpoints.prepare(session_id, expected, roots)

    def recover(self, session_id, revision, root: Path, trust: Path) -> None:
        """Do not modify either local target until a full bundle is verified."""
        root.parent.mkdir(parents=True, exist_ok=True)
        trust.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".umeko-handoff-", dir=root.parent) as temporary:
            staged = Path(temporary)
            projection = staged / "projection"
            self.checkpoints.restore(session_id, revision, projection)
            if any(not (projection / name).is_dir() for name in self._all):
                raise CheckpointError("Checkpoint is missing execution or private trust state")
            private = staged / "incoming-trust"
            (projection / "skill_trust").rename(private)
            operations = ((root, staged / "old-workspace", projection),
                          (trust, staged / "old-trust", private))
            moved, installed = [], []
            try:
                for target, backup, replacement in operations:
                    if target.exists() or target.is_symlink():
                        info = _regular(target)
                        if not stat.S_ISDIR(info.st_mode):
                            raise CheckpointError("Checkpoint restore target is not a directory")
                        target.rename(backup)
                        moved.append((target, backup))
                    replacement.rename(target)
                    installed.append((target, replacement))
            except BaseException:
                for target, replacement in reversed(installed):
                    target.rename(replacement)
                for target, backup in reversed(moved):
                    backup.rename(target)
                raise
