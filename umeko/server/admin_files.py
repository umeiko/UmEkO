"""Administrator access to the deployment's dedicated file staging directory."""

from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
import hashlib
import io
import json
import logging
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import stat
import tempfile
from threading import RLock
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import Depends, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from umeko.file_operations import bounded_path, is_link, operate_files
from umeko.host.obs_checkpoints import CheckpointError, ObsObjects
from umeko.sevenzip_runtime import install_seven_zip, managed_seven_zip, seven_zip_release_root

logger = logging.getLogger(__name__)
_SHA = re.compile(r"[0-9a-f]{64}")
_INVALID_NAME = re.compile(r'[\x00-\x1f\\:<>|"*?]')
_MAX_IMPORT = 128 * 1024 * 1024
_MAX_BINARY = 64 * 1024 * 1024
_MAX_APPROVAL = 64 * 1024
_INSTANCE_CHANGED = "请求命中了另一实例，请刷新文件管理后重试"
_PRIVATE_HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}

RelativePath = Annotated[str, Field(min_length=1, max_length=1024)]
InstanceId = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]


class FileEntry(BaseModel):
    name: str
    directory: bool
    size: int
    modified: datetime


class FileListing(BaseModel):
    instance: str
    cwd: str
    directory: str
    entries: list[FileEntry]
    obs_import: bool
    sevenzip_install: bool
    sevenzip_active: bool


class FileOperation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    instance: InstanceId
    operation: Literal["cp", "mv", "mkdir"]
    path: RelativePath
    destination: RelativePath | None = None


class ObsImport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    instance: InstanceId
    key: RelativePath
    path: RelativePath


class InstallSevenZip(BaseModel):
    model_config = ConfigDict(extra="forbid")
    instance: InstanceId
    path: RelativePath
    dll: RelativePath | None = None


def _relative(value: str) -> str:
    if any(
        part in {"", ".", ".."} or part.startswith(".umeko-") or part.endswith((" ", "."))
        or _INVALID_NAME.search(part) or PureWindowsPath(part).is_reserved()
        for part in value.split("/")
    ):
        raise ValueError("使用管理目录内的相对路径，目录层级用 / 分隔")
    return value


def _path(root: Path, value: str) -> Path:
    return bounded_path(root, _relative(value))


def _regular(source: Path) -> os.stat_result:
    info = source.lstat()
    if is_link(source) or not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
        raise ValueError("只允许访问普通文件，不支持链接或特殊文件")
    return info


def _copy_or_move(root: Path, payload: FileOperation) -> None:
    if (payload.destination is None) != (payload.operation == "mkdir"):
        raise ValueError("复制与移动需要目标路径，新建文件夹只需路径")
    source = _relative(payload.path)
    destination = _relative(payload.destination) if payload.destination else ""
    if payload.operation != "mkdir":
        entry = _path(root, source)
        for child in entry.rglob("*") if entry.is_dir() else (entry,):
            if is_link(child) or not child.is_dir():
                _regular(child)
        if _path(root, destination).exists():
            raise FileExistsError(destination)
    operate_files(payload.operation, source, destination, root=root, recursive=payload.operation == "cp")


def _list_entries(directory: Path) -> list[FileEntry]:
    entries = []
    for child in directory.iterdir():
        try:
            _relative(child.name)
            info = child.lstat()
            is_directory = stat.S_ISDIR(info.st_mode)
            if not is_link(child) and (is_directory or (stat.S_ISREG(info.st_mode) and info.st_nlink == 1)):
                entries.append(FileEntry(
                    name=child.name, directory=is_directory, size=0 if is_directory else info.st_size,
                    modified=datetime.fromtimestamp(info.st_mtime, timezone.utc),
                ))
        except (ValueError, FileNotFoundError):
            continue
    return sorted(entries, key=lambda entry: (not entry.directory, entry.name.casefold(), entry.name))


def _source_config() -> tuple[str, str, str]:
    return (os.getenv("UMEKO_ADMIN_FILES_OBS_BUCKET", "").strip(),
            os.getenv("UMEKO_ADMIN_FILES_OBS_PREFIX", "").strip(),
            os.getenv("UMEKO_ADMIN_SEVENZIP_APPROVAL_KEY", "").strip())


def _objects(bucket: str, prefix: str) -> ObsObjects:
    if not bucket or not prefix:
        raise HTTPException(503, "文件床未配置")
    try:
        return ObsObjects.configured(bucket=bucket, prefix=prefix, timeout=10, retries=0)
    except ValueError as exc:
        raise HTTPException(503, "文件床配置不可用，请检查 OBS 配置") from exc


def _import_object(root: Path, payload: ObsImport) -> None:
    bucket, prefix, approval = _source_config()
    key = _relative(payload.key)
    target = _path(root, payload.path)
    if key == approval:
        raise HTTPException(403, "该对象由文件床发布者维护")
    if target.exists():
        raise FileExistsError(payload.path)
    if not target.parent.is_dir():
        raise FileNotFoundError(payload.path)
    with tempfile.TemporaryDirectory(prefix=".umeko-import-", dir=root) as temporary:
        staged = Path(temporary) / "object"
        with staged.open("xb") as stream:
            _objects(bucket, prefix).read(key, stream, _MAX_IMPORT)
        staged.rename(target)


def _digest(path: Path) -> str:
    if _regular(path).st_size > _MAX_BINARY:
        raise ValueError("7-Zip 安装文件超过 64 MiB")
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        remaining = _MAX_BINARY
        while chunk := stream.read(min(1024 * 1024, remaining + 1)):
            remaining -= len(chunk)
            if remaining < 0:
                raise ValueError("7-Zip 安装文件超过 64 MiB")
            digest.update(chunk)
    return digest.hexdigest()


def _approval_sets(bucket: str, prefix: str, key: str) -> tuple[set[str], set[str]]:
    if not key:
        raise HTTPException(503, "网页 7-Zip 启用未配置")
    content = io.BytesIO()
    _objects(bucket, prefix).read(_relative(key), content, _MAX_APPROVAL)
    try:
        manifest = json.loads(content.getvalue())
        if not isinstance(manifest, dict) or set(manifest) - {"binaries", "dlls"}:
            raise ValueError("unexpected approval format")
        binaries, dlls = manifest.get("binaries"), manifest.get("dlls", [])
        if any(not isinstance(vals, list) or any(not isinstance(item, str) or not _SHA.fullmatch(item)
                                                 for item in vals) for vals in (binaries, dlls)):
            raise ValueError("invalid digest list")
    except ValueError as exc:
        raise HTTPException(502, "7-Zip 批准清单格式无效") from exc
    return set(binaries), set(dlls)


def _install(root: Path, payload: InstallSevenZip) -> str:
    binary = _path(root, payload.path)
    dll = _path(root, payload.dll) if payload.dll else None
    sha = _digest(binary)
    dll_sha = _digest(dll) if dll else None
    binaries, dlls = _approval_sets(*_source_config())
    if sha not in binaries or (dll_sha and dll_sha not in dlls):
        raise HTTPException(403, "所选文件的 SHA-256 不在文件床发布者批准的清单中")
    install_seven_zip(binary, sha, dll=dll, dll_sha256=dll_sha)
    return sha


def _json_mutation(request: Request) -> None:
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
        raise HTTPException(415, "需要 application/json 请求体")


def _validate_root(root: Path, skills: Path) -> None:
    pinned = os.getenv("SEVENZIP_PATH", "").strip()
    binary = Path(shutil.which(pinned) or pinned) if pinned else None
    search = [Path(entry) for entry in os.get_exec_path()]
    if any(path.resolve().is_relative_to(root) for path in (*search, Path.cwd(), binary) if path is not None):
        raise ValueError("管理目录不能位于可执行文件搜索路径中")
    for directory in (seven_zip_release_root(), skills):
        if directory is not None:
            resolved = directory.resolve()
            if root.is_relative_to(resolved) or resolved.is_relative_to(root):
                raise ValueError("管理目录不能与运行二进制或技能库目录重叠")


def mount_admin_files(app, service) -> None:
    root = service.data_root / "ops-files"
    instance = uuid4().hex
    mutex = RLock()

    @contextmanager
    def locked(expected: str | None):
        if expected is not None and expected != instance:
            raise HTTPException(409, _INSTANCE_CHANGED)
        cluster_lock = service.replicas.lock("admin-files") if service.replicas else nullcontext()
        try:
            with mutex, cluster_lock:
                root.mkdir(mode=0o700, exist_ok=True)
                if is_link(root):
                    raise ValueError("管理目录必须是真实目录")
                _validate_root(root, service._skills_library_dir())
                yield
        except FileExistsError as exc:
            raise HTTPException(409, "目标已存在") from exc
        except FileNotFoundError as exc:
            raise HTTPException(404, "文件或目录不存在") from exc
        except PermissionError as exc:
            raise HTTPException(403, "服务账户没有权限访问该文件") from exc
        except CheckpointError as exc:
            raise HTTPException(502, "文件床读取失败，请核对对象和访问权限") from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except OSError as exc:
            raise HTTPException(409, "文件操作未完成，请检查目录状态和磁盘空间") from exc

    route = "/admin/v1/server-files"
    tags = ["server files"]
    json_only = [Depends(_json_mutation)]

    @app.get(route, response_model=FileListing, tags=tags)
    def server_file_listing(response: Response, path: str = Query("", max_length=1024),
                            instance_id: InstanceId | None = Query(None, alias="instance")):
        with locked(instance_id):
            directory = _path(root, path) if path else root
            if not directory.is_dir():
                raise FileNotFoundError(path)
            entries = _list_entries(directory)
        response.headers.update(_PRIVATE_HEADERS)
        bucket, prefix, approval = _source_config()
        pinned = bool(os.getenv("SEVENZIP_PATH", "").strip())
        managed = False
        if not pinned:
            try:
                managed = managed_seven_zip() is not None
            except ValueError:
                pass
        return FileListing(instance=instance, cwd=path, directory=str(directory), entries=entries,
                           obs_import=bool(bucket and prefix),
                           sevenzip_install=bool(bucket and prefix and approval and not pinned),
                           sevenzip_active=managed)

    @app.get(route + "/download", tags=tags, response_class=FileResponse)
    def download_server_file(path: RelativePath, instance_id: InstanceId = Query(alias="instance")):
        with locked(instance_id):
            source = _path(root, path)
            _regular(source)
            return FileResponse(source, filename=source.name, media_type="application/octet-stream",
                                headers=_PRIVATE_HEADERS)

    @app.post(route + "/operation", tags=tags, status_code=204, dependencies=json_only)
    def operate_server_file(payload: FileOperation, request: Request):
        with locked(payload.instance):
            _copy_or_move(root, payload)
        logger.info("Server file %s by %s, instance=%s", payload.operation, request.state.admin["id"], instance)

    @app.post(route + "/import-obs", tags=tags, status_code=204, dependencies=json_only)
    def import_server_file(payload: ObsImport, request: Request):
        with locked(payload.instance):
            _import_object(root, payload)
        logger.info("Server file imported from OBS by %s, instance=%s", request.state.admin["id"], instance)

    @app.post(route + "/sevenzip", tags=tags, dependencies=json_only)
    def install_server_sevenzip(payload: InstallSevenZip, request: Request) -> dict[str, str]:
        with locked(payload.instance):
            sha = _install(root, payload)
        logger.info("Managed 7-Zip activated by %s, instance=%s, sha256=%s", request.state.admin["id"], instance, sha)
        return {"sha256": sha}
