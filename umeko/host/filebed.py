"""Deployment-owned OBS namespace for administrator files, independent of workspace storage."""
from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
import logging
import os
import re

from umeko.host.obs_checkpoints import CheckpointError, ObsObjects

_SEVENZIP = "approved-7zip.json"
_BROWSER = "browser-approved.json"
_SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
Credentials = Callable[[], tuple[str, str] | tuple[str, str, str | None]]


class FilebedConfigurationError(ValueError):
    """The host could not supply a usable configuration or credentials."""


@dataclass(frozen=True, kw_only=True)
class AdminFilebed:
    """A host can supply a credential callback without exporting keys to child processes."""

    # 内网集成位置：宿主读取当前环境存储配置后，在创建子应用前构造本对象。
    # endpoint / bucket 取宿主对象存储的服务地址和当前环境桶名。prefix 为本业务独立的运维目录，
    # 与已有静态包目录并列。credentials 传宿主解密函数的适配器，每次返回 (AK, SK[, 临时令牌])。
    # 传给 create_app(..., admin_filebed=...)。不要传给 object_store，不改工作区开关或进程环境。
    bucket: str
    prefix: str
    endpoint: str = ""
    credentials: Credentials | None = field(default=None, repr=False)
    ca_file: str | None = None
    sevenzip_approval: str = _SEVENZIP
    browser_approval: str = _BROWSER
    allow_upload: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.allow_upload, bool):
            raise FilebedConfigurationError("allow_upload 必须是布尔值")
        object.__setattr__(self, "prefix", self.prefix.strip().rstrip("/"))

    @classmethod
    def from_environment(cls) -> AdminFilebed:
        # Only the bucket may fall back. The workspace prefix must never become a file browser root.
        return cls(
            bucket=os.getenv("UMEKO_ADMIN_FILES_OBS_BUCKET", "").strip() or os.getenv("UMEKO_OBS_BUCKET", "").strip(),
            prefix=os.getenv("UMEKO_ADMIN_FILES_OBS_PREFIX", ""),
            sevenzip_approval=os.getenv("UMEKO_ADMIN_SEVENZIP_APPROVAL_KEY", "").strip(),
            browser_approval=os.getenv("UMEKO_ADMIN_BROWSER_APPROVAL_KEY", "").strip() or _BROWSER,
            allow_upload=os.getenv("UMEKO_ADMIN_FILES_OBS_UPLOAD", "").strip().lower() in {"true", "1"},
        )

    @property
    def configured(self) -> bool:
        return bool(self.bucket and all(_SEGMENT.fullmatch(part) for part in self.prefix.split("/")))

    def separate_from(self, workspace) -> AdminFilebed:
        """A namespace collision disables the optional filebed, leaving the application available."""
        if self.configured and getattr(workspace, "bucket", None) == self.bucket:
            left, right = self.prefix + "/", workspace.prefix.rstrip("/") + "/"
            if left.startswith(right) or right.startswith(left):
                logging.getLogger(__name__).warning("OBS filebed disabled due to overlapping workspace prefixes")
                return replace(self, prefix="")
        return self

    @property
    def reserved(self) -> frozenset[str]:
        # The application must never publish its own approval manifests, even when activation is off.
        return frozenset({_SEVENZIP, _BROWSER, self.sevenzip_approval, self.browser_approval})

    def _connect(self, timeout: int) -> ObsObjects:
        if not self.configured:
            raise FilebedConfigurationError("文件床未配置")
        try:
            if self.credentials is None and not self.endpoint:
                objects = ObsObjects.configured(bucket=self.bucket, prefix=self.prefix, timeout=timeout, retries=0)
            else:
                if not self.credentials or not self.endpoint:
                    raise ValueError("Incomplete host OBS settings")
                values = self.credentials()
                if not isinstance(values, tuple) or len(values) not in (2, 3):
                    raise ValueError("Invalid credential provider result")
                objects = ObsObjects(
                    self.endpoint.strip(), self.bucket, self.prefix, values[0], values[1],
                    token=values[2] if len(values) == 3 else None, ca_file=self.ca_file, timeout=timeout, retries=0,
                )
        except Exception as exc:
            raise FilebedConfigurationError("文件床配置不可用，请检查 OBS 配置") from exc
        return objects

    @contextmanager
    def open(self, *, timeout: int = 10) -> Iterator[ObsObjects]:
        objects = self._connect(timeout)
        try:
            yield objects
        except (CheckpointError, OSError):
            raise
        except Exception as exc:
            raise CheckpointError("OBS operation failed") from exc
        finally:
            if isinstance(objects, ObsObjects):
                objects.client.close()
