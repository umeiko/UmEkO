"""Administrator access to the deployment's dedicated file staging directory."""

import codecs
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
from umeko.host.browser_runtime import approval_key
from umeko.host.obs_checkpoints import CheckpointError, ObsObjects
from umeko.images import ImageInputError, image_data_url
from umeko.sevenzip_runtime import install_seven_zip, managed_seven_zip, seven_zip_release_root

logger = logging.getLogger(__name__)
_SHA = re.compile(r"[0-9a-f]{64}")
_INVALID_NAME = re.compile(r'[\x00-\x1f\\:<>|"*?]')
_MAX_IMPORT = 128 * 1024 * 1024
_MAX_BINARY = 64 * 1024 * 1024
_MAX_APPROVAL = 64 * 1024
_MAX_TEXT_PREVIEW = 64 * 1024
_MAX_IMAGE_PREVIEW = 8 * 1024 * 1024
_OBS_PAGE_SIZE = 100
_TEXT_SUFFIXES = {
    ".txt", ".md", ".csv", ".tsv", ".json", ".jsonl", ".yaml", ".yml", ".toml", ".ini", ".cfg",
    ".log", ".xml", ".html", ".htm", ".svg", ".mmd", ".drawio",
}
_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff"}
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


class ObsFileEntry(BaseModel):
    key: str
    name: str
    directory: bool
    size: int | None = None
    modified: str | None = None


class ObsFileListing(BaseModel):
    folder: str
    entries: list[ObsFileEntry]
    next_cursor: str | None = None


class ObsFilePreview(BaseModel):
    key: str
    size: int
    modified: str | None = None
    kind: Literal["text", "image", "metadata"] = "metadata"
    content: str | None = None
    truncated: bool = False
    reason: Literal["unsupported", "too_large", "invalid_content"] | None = None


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


def _check_object_key(key: str, approval: str) -> str:
    relative = _relative(key)
    if relative in {approval, approval_key()}:
        raise HTTPException(403, "该对象由文件床发布者维护")
    return relative


def _entry_key(name: str, namespace: str, folder_prefix: str, approval: str) -> str | None:
    key = name.removeprefix(namespace).removesuffix("/")
    if (key in {approval, approval_key()} or not name.startswith(folder_prefix)
            or not name.removeprefix(folder_prefix).removesuffix("/")):
        return None
    try:
        _relative(key)
    except ValueError:
        key = None
    return key


def _browse_objects(objects: ObsObjects, folder: str, cursor: str | None, approval: str) -> ObsFileListing:
    if folder:
        _relative(folder)
    relative_prefix = f"{folder}/" if folder else ""
    if cursor and not cursor.startswith(relative_prefix):
        raise ValueError("分页游标与当前目录不匹配")
    body = objects.list_folder(folder, cursor, _OBS_PAGE_SIZE)
    namespace = objects.prefix + "/"
    folder_prefix = namespace + relative_prefix
    raw_keys = []
    entries = []
    for item in body.commonPrefixs or []:
        raw_keys.append(item.prefix)
        key = _entry_key(item.prefix, namespace, folder_prefix, approval)
        if key is not None and "/" not in key.removeprefix(relative_prefix):
            entries.append(ObsFileEntry(key=key, name=key.rsplit("/", 1)[-1], directory=True))
    for item in body.contents or []:
        raw_keys.append(item.key)
        key = _entry_key(item.key, namespace, folder_prefix, approval)
        if key is not None and not item.key.endswith("/") and "/" not in key.removeprefix(relative_prefix):
            entries.append(ObsFileEntry(key=key, name=key.rsplit("/", 1)[-1], directory=False,
                                        size=item.size, modified=item.lastModified))
    marker = body.next_marker or max(raw_keys, default="")
    next_cursor = None
    if body.is_truncated and marker.startswith(folder_prefix):
        candidate = marker.removeprefix(namespace)
        if candidate > (cursor or ""):
            next_cursor = candidate
    entries.sort(key=lambda entry: (not entry.directory, entry.name.casefold(), entry.name))
    return ObsFileListing(folder=folder, entries=entries, next_cursor=next_cursor)


def _preview_text(objects: ObsObjects, view: ObsFilePreview) -> None:
    size = min(view.size, _MAX_TEXT_PREVIEW)
    raw = objects.read_prefix(view.key, size) if size else b""
    try:
        view.truncated = len(raw) < view.size
        text = codecs.getincrementaldecoder("utf-8-sig")().decode(raw, final=not view.truncated)
        if any(ord(char) < 32 and char not in "\n\r\t" for char in text):
            raise ValueError("binary content")
    except ValueError:
        view.reason = "invalid_content"
    else:
        view.kind = "text"
        view.content = text


def _preview_image(objects: ObsObjects, view: ObsFilePreview) -> None:
    if view.size > _MAX_IMAGE_PREVIEW:
        view.reason = "too_large"
    else:
        with tempfile.TemporaryDirectory(prefix="umeko-obs-preview-") as temporary:
            source = Path(temporary) / "image"
            with source.open("xb") as stream:
                objects.read(view.key, stream, _MAX_IMAGE_PREVIEW)
            try:
                view.content = image_data_url(source)
            except ImageInputError:
                view.reason = "invalid_content"
            else:
                view.kind = "image"


def _preview_object(objects: ObsObjects, key: str) -> ObsFilePreview:
    metadata = objects.metadata(key)
    view = ObsFilePreview(key=key, size=metadata.contentLength, modified=metadata.lastModified)
    suffix = Path(key).suffix.lower()
    if suffix in _TEXT_SUFFIXES:
        _preview_text(objects, view)
    elif suffix in _IMAGE_SUFFIXES:
        _preview_image(objects, view)
    else:
        view.reason = "unsupported"
    return view


@contextmanager
def _obs_read(message: str):
    try:
        yield
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except (CheckpointError, OSError) as exc:
        raise HTTPException(502, message) from exc


def _import_object(root: Path, payload: ObsImport) -> None:
    bucket, prefix, approval = _source_config()
    key = _check_object_key(payload.key, approval)
    target = _path(root, payload.path)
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
    app.state.files_instance = instance
    mutex = RLock()

    def check_instance(expected: str | None) -> None:
        if expected is not None and expected != instance:
            raise HTTPException(409, _INSTANCE_CHANGED)

    @contextmanager
    def locked(expected: str | None):
        check_instance(expected)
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

    @app.get(route + "/obs", response_model=ObsFileListing, tags=tags)
    def list_filebed_objects(
        response: Response, folder: str = Query("", max_length=1024), cursor: str | None = Query(None, max_length=1024),
        instance_id: InstanceId | None = Query(None, alias="instance"),
    ):
        check_instance(instance_id)
        bucket, prefix, approval = _source_config()
        with _obs_read("文件床目录读取失败，请核对 OBS 列举权限"):
            listing = _browse_objects(_objects(bucket, prefix), folder, cursor, approval)
        response.headers.update(_PRIVATE_HEADERS)
        return listing

    @app.get(route + "/obs/preview", response_model=ObsFilePreview, tags=tags)
    def preview_filebed_object(
        response: Response, key: RelativePath, instance_id: InstanceId | None = Query(None, alias="instance"),
    ):
        check_instance(instance_id)
        bucket, prefix, approval = _source_config()
        with _obs_read("文件床预览失败，请核对对象和读取权限"):
            preview = _preview_object(_objects(bucket, prefix), _check_object_key(key, approval))
        response.headers.update(_PRIVATE_HEADERS)
        return preview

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
