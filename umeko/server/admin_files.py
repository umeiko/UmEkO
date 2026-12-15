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

from anyio import open_file, to_thread
from fastapi import Depends, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from umeko.file_operations import bounded_path, is_link, operate_files
from umeko.host.filebed import AdminFilebed, FilebedConfigurationError
from umeko.host.obs_checkpoints import CheckpointError, ObsObjects
from umeko.images import ImageInputError, image_data_url
from umeko.sevenzip_runtime import install_seven_zip, managed_seven_zip, seven_zip_release_root

logger = logging.getLogger(__name__)
_SHA = re.compile(r"[0-9a-f]{64}")
_INVALID_NAME = re.compile(r'[\x00-\x1f\\:<>|"*?]')
_MAX_IMPORT = 128 * 1024 * 1024
_MAX_UPLOAD = 500 * 1024 * 1024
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
    obs_upload: bool
    sevenzip_install: bool
    sevenzip_active: bool


class ObsUploadResult(BaseModel):
    key: str
    size: int
    sha256: str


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


def _check_object_key(key: str, filebed: AdminFilebed) -> str:
    relative = _relative(key)
    if relative in filebed.reserved:
        raise HTTPException(403, "该对象由文件床发布者维护")
    return relative


def _entry_key(name: str, namespace: str, folder_prefix: str, filebed: AdminFilebed) -> str | None:
    key = name.removeprefix(namespace).removesuffix("/")
    if (key in filebed.reserved or not name.startswith(folder_prefix)
            or not name.removeprefix(folder_prefix).removesuffix("/")):
        return None
    try:
        _relative(key)
    except ValueError:
        key = None
    return key


def _browse_objects(objects: ObsObjects, folder: str, cursor: str | None, filebed: AdminFilebed) -> ObsFileListing:
    relative_prefix = f"{folder}/" if folder else ""
    body = objects.list_folder(folder, cursor, _OBS_PAGE_SIZE)
    namespace = objects.prefix + "/"
    folder_prefix = namespace + relative_prefix
    raw_keys = []
    entries = []
    for item in body.commonPrefixs or []:
        raw_keys.append(item.prefix)
        key = _entry_key(item.prefix, namespace, folder_prefix, filebed)
        if key is not None and "/" not in key.removeprefix(relative_prefix):
            entries.append(ObsFileEntry(key=key, name=key.rsplit("/", 1)[-1], directory=True))
    for item in body.contents or []:
        raw_keys.append(item.key)
        key = _entry_key(item.key, namespace, folder_prefix, filebed)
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
def _obs_operation(message: str):
    try:
        yield
    except FilebedConfigurationError as exc:
        raise HTTPException(503, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except (CheckpointError, OSError) as exc:
        raise HTTPException(502, message) from exc


def _put_object(filebed: AdminFilebed, key: str, source: Path) -> None:
    with filebed.open(timeout=60) as objects:
        objects.put(key, source)


async def _upload_object(request: Request, key: str, filebed: AdminFilebed) -> ObsUploadResult:
    if not filebed.allow_upload:
        raise HTTPException(403, "文件床上传未开启")
    if not filebed.configured:
        raise HTTPException(503, "文件床未配置")
    relative = _check_object_key(key, filebed)
    if "%" in relative or len(f"{filebed.prefix}/{relative}".encode()) > 1024:
        raise HTTPException(400, "文件床对象路径无效")
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/octet-stream":
        raise HTTPException(415, "需要 application/octet-stream 请求体")
    raw_length = request.headers.get("content-length")
    if raw_length is not None and (not raw_length.isdecimal() or len(raw_length) > 20):
        raise HTTPException(400, "上传文件为空或长度不符")
    length = int(raw_length) if raw_length is not None else None
    if length is not None and length > _MAX_UPLOAD:
        raise HTTPException(413, "上传文件超过 500 MiB")
    size = 0
    digest = hashlib.sha256()
    with tempfile.TemporaryDirectory(prefix="umeko-filebed-") as temporary:
        source = Path(temporary) / "upload"
        async with await open_file(source, "xb") as stream:
            async for chunk in request.stream():
                size += len(chunk)
                if size > _MAX_UPLOAD:
                    raise HTTPException(413, "上传文件超过 500 MiB")
                digest.update(chunk)
                await stream.write(chunk)
        if size == 0 or (length is not None and size != length):
            raise HTTPException(400, "上传文件为空或长度不符")
        await to_thread.run_sync(_put_object, filebed, relative, source)
    return ObsUploadResult(key=relative, size=size, sha256=digest.hexdigest())


def _import_object(root: Path, payload: ObsImport, filebed: AdminFilebed) -> None:
    key = _check_object_key(payload.key, filebed)
    target = _path(root, payload.path)
    if target.exists():
        raise FileExistsError(payload.path)
    if not target.parent.is_dir():
        raise FileNotFoundError(payload.path)
    with tempfile.TemporaryDirectory(prefix=".umeko-import-", dir=root) as temporary:
        staged = Path(temporary) / "object"
        with staged.open("xb") as stream, filebed.open() as objects:
            objects.read(key, stream, _MAX_IMPORT)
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


def _approval_sets(filebed: AdminFilebed) -> tuple[set[str], set[str]]:
    key = filebed.sevenzip_approval
    if not key:
        raise HTTPException(503, "网页 7-Zip 启用未配置")
    content = io.BytesIO()
    relative = _relative(key)
    with filebed.open() as objects:
        objects.read(relative, content, _MAX_APPROVAL)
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


def _install(root: Path, payload: InstallSevenZip, filebed: AdminFilebed) -> str:
    binary = _path(root, payload.path)
    dll = _path(root, payload.dll) if payload.dll else None
    sha = _digest(binary)
    dll_sha = _digest(dll) if dll else None
    binaries, dlls = _approval_sets(filebed)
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
    filebed = service.admin_filebed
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
        except FilebedConfigurationError as exc:
            raise HTTPException(503, str(exc)) from exc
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
        pinned = bool(os.getenv("SEVENZIP_PATH", "").strip())
        managed = False
        if not pinned:
            try:
                managed = managed_seven_zip() is not None
            except ValueError:
                pass
        return FileListing(instance=instance, cwd=path, directory=str(directory), entries=entries,
                           obs_import=filebed.configured, obs_upload=filebed.configured and filebed.allow_upload,
                           sevenzip_install=bool(filebed.configured and filebed.sevenzip_approval and not pinned),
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
        with _obs_operation("文件床目录读取失败，请核对 OBS 列举权限"):
            if folder:
                _relative(folder)
            if cursor and not cursor.startswith(folder + "/" if folder else ""):
                raise ValueError("分页游标与当前目录不匹配")
            with filebed.open() as objects:
                listing = _browse_objects(objects, folder, cursor, filebed)
        response.headers.update(_PRIVATE_HEADERS)
        return listing

    @app.get(route + "/obs/preview", response_model=ObsFilePreview, tags=tags)
    def preview_filebed_object(
        response: Response, key: RelativePath, instance_id: InstanceId | None = Query(None, alias="instance"),
    ):
        check_instance(instance_id)
        with _obs_operation("文件床预览失败，请核对对象和读取权限"):
            relative = _check_object_key(key, filebed)
            with filebed.open() as objects:
                preview = _preview_object(objects, relative)
        response.headers.update(_PRIVATE_HEADERS)
        return preview

    # 内网若复用宿主上传路由，务必先验证发布权限，限定到此运维前缀，禁止写入两份批准清单。
    # 桶、前缀和密钥只由部署方提供。此入口使用独立的管理员登录态，不能挂到匿名静态资源路由。
    @app.put(route + "/obs/{key:path}", tags=tags, openapi_extra={"requestBody": {
        "required": True, "content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}},
    }})
    async def upload_filebed_object(key: RelativePath, request: Request, response: Response) -> ObsUploadResult:
        with _obs_operation("文件床上传失败，请核对写入权限和临时磁盘空间"):
            result = await _upload_object(request, key, filebed)
        response.headers.update(_PRIVATE_HEADERS)
        logger.info("OBS upload by %s, instance=%s, bytes=%d, sha256=%s",
                    request.state.admin["id"], instance, result.size, result.sha256)
        return result

    @app.post(route + "/operation", tags=tags, status_code=204, dependencies=json_only)
    def operate_server_file(payload: FileOperation, request: Request):
        with locked(payload.instance):
            _copy_or_move(root, payload)
        logger.info("Server file %s by %s, instance=%s", payload.operation, request.state.admin["id"], instance)

    @app.post(route + "/import-obs", tags=tags, status_code=204, dependencies=json_only)
    def import_server_file(payload: ObsImport, request: Request):
        with locked(payload.instance):
            _import_object(root, payload, filebed)
        logger.info("Server file imported from OBS by %s, instance=%s", request.state.admin["id"], instance)

    @app.post(route + "/sevenzip", tags=tags, dependencies=json_only)
    def install_server_sevenzip(payload: InstallSevenZip, request: Request) -> dict[str, str]:
        with locked(payload.instance):
            sha = _install(root, payload, filebed)
        logger.info("Managed 7-Zip activated by %s, instance=%s, sha256=%s", request.state.admin["id"], instance, sha)
        return {"sha256": sha}
