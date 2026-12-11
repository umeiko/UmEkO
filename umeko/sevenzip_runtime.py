"""Publish an operator-approved native 7-Zip release without restarting UmEkO."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import uuid

from umeko.file_operations import is_link

_SHA256 = re.compile(r"[0-9a-fA-F]{64}")
_RELEASE_ID = re.compile(r"[0-9a-f]{32}")
_MAX_BINARY_BYTES = 64 * 1024 * 1024


def seven_zip_release_root() -> Path | None:
    configured = os.environ.get("UMEKO_SEVENZIP_DIR", "").strip()
    if configured:
        root = Path(configured).expanduser()
        if not root.is_absolute():
            raise ValueError("UMEKO_SEVENZIP_DIR 必须是绝对路径")
    else:
        home = Path(os.path.expanduser("~"))
        root = home / ".umeko" / "sevenzip" if home.is_absolute() else None
    return root / f"{sys.platform}-{platform.machine().lower()}" if root is not None else None


def _binary_name() -> str:
    return "7z.exe" if os.name == "nt" else "7zz"


def _active_release(pointer: Path) -> str | None:
    try:
        if is_link(pointer) or not pointer.is_file():
            raise ValueError("7-Zip 激活记录无效，请重新安装已批准版本")
        with pointer.open("rb") as content:
            release_id = content.read(33).decode("ascii")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError) as exc:
        raise ValueError("无法读取 7-Zip 激活记录，请检查运行目录") from exc
    if not _RELEASE_ID.fullmatch(release_id):
        raise ValueError("7-Zip 激活记录无效，请重新安装已批准版本")
    return release_id


def managed_seven_zip() -> str | None:
    root = seven_zip_release_root()
    release_id = _active_release(root / "active") if root is not None else None
    if root is None or release_id is None:
        return None
    binary = root / release_id / _binary_name()
    if not binary.is_file() or is_link(binary.parent) or is_link(binary) or not os.access(binary, os.X_OK):
        raise ValueError("已激活的 7-Zip 文件不可用，请检查运行目录或重新安装已批准版本")
    return str(binary)


def _copy_verified(source: Path, target: Path, expected: str) -> None:
    if not _SHA256.fullmatch(expected):
        raise ValueError("SHA-256 必须是 64 位十六进制字符串")
    if not source.is_file() or is_link(source):
        raise ValueError("安装来源必须是已下载的普通文件")
    digest = hashlib.sha256()
    size = 0
    with source.open("rb") as original, target.open("xb") as staged:
        while chunk := original.read(1024 * 1024):
            size += len(chunk)
            if size > _MAX_BINARY_BYTES:
                raise ValueError("7-Zip 安装文件超过 64 MiB")
            digest.update(chunk)
            staged.write(chunk)
    if digest.hexdigest() != expected.lower():
        raise ValueError(f"{target.name} 的 SHA-256 与批准的摘要不一致")


def _probe(binary: Path) -> None:
    try:
        result = subprocess.run(
            [str(binary), "i", "-sccUTF-8"], cwd=binary.parent, stdin=subprocess.DEVNULL,
            capture_output=True, timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError("7-Zip 无法运行，请检查系统、CPU 架构和执行权限") from exc
    if result.returncode or b"7-Zip" not in result.stdout or b"Formats:" not in result.stdout:
        raise ValueError("7-Zip 未通过启动检查，请检查二进制及其运行依赖")
    if not re.search(rb"[ \t]zip[ \t]+zip\b", result.stdout, re.IGNORECASE):
        raise ValueError("此 7-Zip 构建未提供 ZIP 支持，请使用完整版或支持 ZIP 的独立命令行版")


def install_seven_zip(source: Path, sha256: str, *, dll: Path | None = None, dll_sha256: str | None = None) -> Path:
    """Validate private copies before publishing one atomic activation record."""
    if os.environ.get("SEVENZIP_PATH", "").strip():
        raise ValueError("SEVENZIP_PATH 固定了 7-Zip 路径。启用托管安装时，请先取消该部署设置")
    if (dll is None) != (dll_sha256 is None) or (dll is not None and os.name != "nt"):
        raise ValueError("仅 Windows 支持同时提供 --dll 和 --dll-sha256")

    root = seven_zip_release_root()
    if root is None:
        raise ValueError("当前服务账户没有主目录，请设置 UMEKO_SEVENZIP_DIR")
    root.mkdir(parents=True, mode=0o700, exist_ok=True)
    release = root / uuid.uuid4().hex
    release.mkdir(mode=0o700)
    binary = release / _binary_name()
    try:
        _copy_verified(source, binary, sha256)
        if dll is not None and dll_sha256 is not None:
            _copy_verified(dll, release / "7z.dll", dll_sha256)
        if os.name != "nt":
            binary.chmod(0o700)
        _probe(binary)
    except BaseException:
        shutil.rmtree(release, ignore_errors=True)
        raise

    # Keep previous releases for operations which have already resolved their binary path.
    with tempfile.TemporaryDirectory(dir=root, prefix=".activate-") as temporary:
        pointer = Path(temporary) / "active"
        pointer.write_text(release.name, encoding="ascii")
        pointer.replace(root / "active")
    return binary
