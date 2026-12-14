"""Resolve a deployment-owned Chromium or materialize a pinned filebed release on demand."""
from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path, PureWindowsPath
import re
import tempfile
from threading import Lock

from umeko.archives import ARCHIVE_SUFFIXES, extract_archive
from umeko.config import Settings
from umeko.file_operations import bounded_path, is_link
from umeko.host.obs_checkpoints import CheckpointError, ObsObjects

_INSTALL = Lock()
_SHA = re.compile(r"[0-9a-f]{64}")
_LIMIT = 384 * 1024 * 1024
_NAMES = {"chrome", "chromium", "chromium-browser", "google-chrome", "google-chrome-stable",
          "chrome-headless-shell", "headless_shell", "Google Chrome", "Chromium"}
if os.name == "nt":
    _NAMES = {name + ".exe" for name in _NAMES}


def approval_key() -> str:
    return os.getenv("UMEKO_ADMIN_BROWSER_APPROVAL_KEY", "").strip() or "browser-approved.json"


def browser_roots() -> list[Path]:
    """Only deployment-controlled locations may provide an executable without a signed-off package."""
    if os.name == "nt":
        roots = [Path(os.environ[key]) / "Google/Chrome/Application"
                 for key in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA") if os.environ.get(key)]
        cache = Path(os.getenv("LOCALAPPDATA") or Path.home()) / "ms-playwright"
    else:
        roots = [Path(p) for p in ("/usr/bin", "/usr/local/bin", "/usr/lib/chromium", "/opt/google/chrome",
                                   "/opt/chrome", "/opt/chromium",
                                   "/ms-playwright", "/Applications/Google Chrome.app/Contents/MacOS")]
        cache = Path(os.getenv("XDG_CACHE_HOME") or Path.home() / ".cache") / "ms-playwright"
    roots.append(cache)
    roots.extend(Path(value) for value in (os.getenv("PLAYWRIGHT_BROWSERS_PATH", ""),
                                           os.getenv("UMEKO_BROWSER_DIR", "")) if value)
    return [root for root in roots if root.is_absolute() and root != root.parent]


def _relative(value: str) -> str:
    if any(part in {"", ".", ".."} or part.endswith((" ", ".")) or PureWindowsPath(part).is_reserved()
           or re.search(r'[\x00-\x1f\\:<>|"*?]', part) for part in value.split("/")):
        raise ValueError("请使用 / 分隔的相对路径，不允许上级目录或特殊字符。")
    return value


def validate_source(key: str, path: str, data_root: Path) -> None:
    if key:
        if _relative(key) in {approval_key(), os.getenv("UMEKO_ADMIN_SEVENZIP_APPROVAL_KEY", "").strip()}:
            raise ValueError("不能将批准清单作为内核。")
        if path and (Path(_relative(path)).name not in _NAMES or Path(key).suffix.lower() not in ARCHIVE_SUFFIXES):
            raise ValueError("仅压缩包支持指定包内 Chrome 可执行文件。")
    elif path:
        binary = Path(path)
        if not binary.is_absolute() or ".." in binary.parts or "\x00" in path or binary.name not in _NAMES:
            raise ValueError("请输入 Chrome 或 Chromium 可执行文件的绝对路径。")
        if binary.is_relative_to(data_root) or not any(binary.is_relative_to(root) for root in browser_roots()):
            raise ValueError("Chrome 路径不在部署允许的安装目录内。")


def _local_binary(path: str, data_root: Path) -> Path:
    binary = Path(path).resolve()
    validate_source("", str(binary), data_root)
    if not binary.is_file() or not os.access(binary, os.X_OK):
        raise ValueError("Chrome 文件不存在或没有执行权限，请核对当前实例的路径。")
    return binary


def _objects() -> ObsObjects:
    bucket = os.getenv("UMEKO_ADMIN_FILES_OBS_BUCKET", "").strip()
    prefix = os.getenv("UMEKO_ADMIN_FILES_OBS_PREFIX", "").strip()
    if not bucket or not prefix:
        raise ValueError("未配置运维文件床。")
    return ObsObjects.configured(bucket=bucket, prefix=prefix, timeout=20, retries=0)


def approved_digest(key: str) -> str:
    """Pin the publisher's hash at configuration time, never a hash supplied by a tool or UI."""
    content = io.BytesIO()
    try:
        _objects().read(_relative(approval_key()), content, 64 * 1024)
        mapping = json.loads(content.getvalue())
    except (OSError, ValueError, CheckpointError) as exc:
        raise ValueError("无法读取浏览器批准清单，请检查文件床、对象权限和 JSON 格式。") from exc
    digest = mapping.get(key) if isinstance(mapping, dict) else None
    if not isinstance(digest, str) or not _SHA.fullmatch(digest.lower()):
        raise ValueError("文件床发布者尚未批准此内核，请核对对象路径与 SHA-256 清单。")
    return digest.lower()


def _download(key: str, digest: str, directory: Path) -> Path:
    suffix = next((ext for ext in (".tar.gz", ".tar.xz", ".tar.bz2") if key.lower().endswith(ext)),
                  Path(key).suffix.lower())
    archive = suffix in ARCHIVE_SUFFIXES
    source = directory / ("bundle" + suffix if archive else "chrome.exe" if os.name == "nt" else "chrome")
    with source.open("xb") as target:
        _objects().read(key, target, _LIMIT)
    checksum = hashlib.sha256()
    with source.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            checksum.update(chunk)
    if checksum.hexdigest() != digest:
        raise ValueError("浏览器文件的 SHA-256 与已批准版本不一致，已拒绝运行。")
    if archive:
        bundle = extract_archive(source)
    else:
        bundle = directory / "bundle"
        bundle.mkdir()
        source.rename(bundle / source.name)
    return bundle


def _entry(directory: Path, path: str) -> Path:
    if is_link(directory) or not directory.is_dir():
        raise ValueError("浏览器缓存目录无效。")
    if not path:
        matches = [item for item in directory.rglob("*") if item.name in _NAMES and item.is_file()]
        if len(matches) != 1:
            raise ValueError("无法唯一确定内核，请填写压缩包内的 Chrome 相对路径。")
        path = matches[0].relative_to(directory).as_posix()
    binary = bounded_path(directory, path)
    if binary.name not in _NAMES or not binary.is_file() or binary.stat().st_nlink != 1:
        raise ValueError("指定的 Chrome 可执行文件在包内不存在或类型不支持。")
    return binary


def _install(settings: Settings, root: Path) -> Path:
    key, digest, path = settings.browser_obs_key, settings.browser_sha256, settings.browser_executable_path
    if not _SHA.fullmatch(digest):
        raise ValueError("浏览器版本尚未批准，请管理员重新保存配置。")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if is_link(root):
        raise ValueError("浏览器缓存目录不能是链接。")
    release = root / digest
    with _INSTALL:
        if not release.exists():
            with tempfile.TemporaryDirectory(dir=root) as temporary:
                bundle = _download(key, digest, Path(temporary))
                _entry(bundle, path)
                try:
                    bundle.rename(release)
                except OSError:
                    # Another process may have atomically published the same immutable release.
                    if not release.is_dir():
                        raise
        binary = _entry(release, path)
        if os.name != "nt" and not os.access(binary, os.X_OK):
            binary.chmod(0o700)
    return binary


def resolve_browser(settings: Settings, data_root: Path) -> str | None:
    """Called only by a probe or an actual browser launch, never during process or agent startup."""
    key, path = settings.browser_obs_key, settings.browser_executable_path
    validate_source(key, path, data_root)
    binary = None
    try:
        if key:
            binary = _install(settings, data_root / "browser-runtime")
        elif path:
            binary = _local_binary(path, data_root)
    except CheckpointError as exc:
        raise ValueError("内核下载失败，请检查文件床权限、对象路径和 384 MiB 大小限制。") from exc
    except OSError as exc:
        raise ValueError("内核准备失败，请检查运行目录权限和磁盘空间。") from exc
    return str(binary) if binary else None
