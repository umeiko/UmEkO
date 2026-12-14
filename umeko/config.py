"""部署配置从 dotenv 加载，模型配置从共享 Provider 注册表解析。

基座只保留通用项：双模型配置、上下文窗口、子 Agent 回合上限。
领域配置（渲染、引擎、领域开关等）由各领域项目在自己的 Settings 中扩展。
"""

from __future__ import annotations

import os
import ipaddress
import re
import ssl
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

from dotenv import dotenv_values, load_dotenv

from umeko import runtime


@dataclass(frozen=True)
class ModelConfig:
    """单个模型的 OpenAI 兼容 API 配置。"""

    name: str
    api_key: str
    base_url: str
    # 模型 API 代理。None 表示直连；LLM 客户端始终忽略系统代理环境变量。
    proxy: str | None = None
    # 在默认信任库之外追加的公司 CA（PEM）；不关闭证书校验。
    ca_file: str | None = None
    # 注册表模型 ID：同一模型的所有客户端共用并发额度；0 表示不限制。
    model_id: str | None = None
    max_concurrent_requests: int = 0
    queue_factory: Callable[[ModelConfig], object] | None = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class DownloadConfig:
    """仅由部署管理员配置的下载信任策略，不接受模型工具参数修改。"""

    ca_file: str | None = None
    blocked_hosts: tuple[str, ...] = ()
    insecure_tls_hosts: tuple[str, ...] = ()


@dataclass(frozen=True)
class Settings:
    text_model: ModelConfig
    # 主 Agent 上下文窗口，用于 UI 占用估算与压缩提示。不同兼容端点无法统一
    # 返回精确 tokenizer 结果，因此这里只作为容量参考，不参与供应商计费。
    context_window: int = 128000
    # 显式视觉模型；None 时 image_reasoning 可复用具有原生视觉能力的主/子模型。
    vision_model: ModelConfig | None = None
    text_model_vision: bool = False  # 文本（主）模型是否具备原生多模态能力
    # 子 Agent（文件子 Agent / Skill 生成 Agent）独立模型；None = 跟随主模型。
    # 由用户级模型偏好解析得出，不来自 .env。
    sub_model: ModelConfig | None = None
    sub_model_vision: bool = False  # 子 Agent 模型是否具备原生多模态能力
    # 文件子 Agent 允许的 function-calling 回合数；一回合可包含多个工具调用。
    # 图片质检在部分兼容端点上会退化为每回合只调用一个工具，因此默认高于主 Agent。
    max_subagent_tool_iterations: int = 24
    # 主 Agent 单次请求允许的 function-calling 回合数
    max_tool_iterations: int = 8
    # 浏览器入口路径；空字符串表示部署在域名根目录。修改后重启。
    base_path: str = ""
    data_root: str = "server_data"
    # load_settings 使用持久化 Provider；直接构造 Settings 仍支持显式注入模型。
    registry_managed: bool = False
    public_url: str = field(default="", hash=False)
    task_workers: int = 4
    task_queue_limit: int = 100
    task_caller_limit: int = 20
    task_retention_seconds: int = 86400
    tmp_idle_seconds: int = 3600
    machine_idle_seconds: int = 900
    task_timeout_seconds: int = 3600
    # 管理面独立入口前缀；不继承用户面的 base_path。留空表示管理端口根路径。
    admin_base_path: str = ""
    download: DownloadConfig = DownloadConfig()
    database_url: str | None = field(default=None, repr=False)
    # Optional independently built frontend. None uses bundled assets.
    ui_dir: str | None = None
    serve_ui: bool = True
    replica_mode: bool = False
    replica_data_volume_id: str | None = None
    replica_skills_volume_id: str | None = None
    browser_enabled: bool = False
    browser_sandbox: bool = True
    browser_executable_path: str = ""
    browser_obs_key: str = ""
    browser_sha256: str = ""

    def update_public_url(self, value: str) -> None:
        """Apply a trusted, process-local public URL without changing the route prefix."""
        object.__setattr__(self, "public_url", normalize_public_url(value, self.base_path))


def normalize_base_path(value: str, setting_name: str = "UMEKO_BASE_PATH") -> str:
    value = value.strip()
    if value in {"", "/"}:
        return ""
    value = value.rstrip("/")
    if (not re.fullmatch(r"(?:/[A-Za-z0-9._~-]+)+", value)
            or any(part in {".", ".."} for part in value.split("/"))):
        raise RuntimeError(
            f"{setting_name} 必须是 /doc-master/consistency/image-text 这样的路径，"
            "不含域名、查询参数、空格或 . / .. 路径段。"
        )
    return value


def _load_ca_file(env_path: Path, setting_name: str, values: Mapping[str, str | None] = os.environ) -> str | None:
    value = (values.get(setting_name) or "").strip()
    if not value:
        return None
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = env_path.resolve().parent / path
    try:
        # 启动即报错，避免直到提问时才发现证书文件缺失或格式错误。
        ssl.create_default_context().load_verify_locations(cafile=str(path))
    except (OSError, ssl.SSLError) as exc:
        raise RuntimeError(f"{setting_name} 无法加载 CA 证书：{path} ({exc})") from exc
    return str(path.resolve())


def normalize_download_host(value: str) -> str:
    """精确主机名或 IP；不支持 URL、端口、通配符及网段。"""
    value = value.strip().rstrip(".").lower()
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        pass
    value = value.encode("idna").decode("ascii")
    if len(value) > 253 or not re.fullmatch(
        r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*", value
    ):
        raise ValueError("须为精确主机名或 IP，不含协议、端口、路径、通配符或网段")
    return value


def _load_download_hosts(setting_name: str, values: Mapping[str, str | None]) -> tuple[str, ...]:
    try:
        return tuple(dict.fromkeys(normalize_download_host(host) for host in
                                   (values.get(setting_name) or "").split(",") if host.strip()))
    except ValueError as exc:
        raise RuntimeError(f"{setting_name}：{exc}") from exc


def load_download_config(env_path: Path, values: Mapping[str, str | None] = os.environ) -> DownloadConfig:
    return DownloadConfig(
        ca_file=_load_ca_file(env_path, "UMEKO_DOWNLOAD_CA_FILE", values),
        blocked_hosts=_load_download_hosts("UMEKO_DOWNLOAD_BLOCKED_HOSTS", values),
        insecure_tls_hosts=_load_download_hosts("UMEKO_DOWNLOAD_TLS_INSECURE_HOSTS", values),
    )


def normalize_public_url(value: str, base_path: str) -> str:
    value = value.strip().rstrip("/")
    if not value:
        return ""
    parsed = urlsplit(value)
    if (parsed.scheme not in {"http", "https"} or not parsed.netloc
            or parsed.username or parsed.password or parsed.query or parsed.fragment
            or parsed.path != base_path):
        raise RuntimeError("UMEKO_PUBLIC_URL 必须是外部完整服务地址，路径须与 UMEKO_BASE_PATH 一致")
    return value


def model_config_unconfigured(settings) -> bool:
    """主模型是否为占位配置（无 .env 启动）。"""
    tm = settings.text_model
    return not tm.api_key or "unconfigured" in tm.base_url


def resolve_env_path(env_path: str | Path | None = None) -> Path:
    if env_path is None:
        # 冻结（离线包）时优先读 exe 旁边的 .env，其次 CWD；源码运行维持 ./.env
        candidates = (
            [runtime.app_dir() / ".env", Path(".env")]
            if runtime.is_frozen()
            else [Path(".env")]
        )
        env_path = next((p for p in candidates if p.is_file()), candidates[-1])
    return Path(env_path)


def load_replica_volume_id(setting_name: str) -> str | None:
    value = os.getenv(setting_name, "").strip()
    if value and re.fullmatch(r"[0-9a-f]{32}", value) is None:
        raise RuntimeError(f"{setting_name} 必须为 32 位小写十六进制卷标识")
    return value or None


def load_settings(env_path: str | Path | None = None, data_root: str | Path | None = None) -> Settings:
    env_path = resolve_env_path(env_path)
    load_dotenv(env_path)
    ui_dir = (os.getenv("UMEKO_UI_DIR") or "").strip()
    if ui_dir:
        ui_path = Path(ui_dir).expanduser()
        if not ui_path.is_absolute():
            ui_path = env_path.resolve().parent / ui_path
        ui_dir = str(ui_path.resolve())
    serve_ui = os.getenv("UMEKO_SERVE_UI", "true").strip().lower()
    if serve_ui not in {"true", "false", "1", "0"}:
        raise RuntimeError("UMEKO_SERVE_UI 必须为 true 或 false")
    replica_mode = os.getenv("UMEKO_REPLICA_MODE", "false").strip().lower()
    if replica_mode not in {"true", "false", "1", "0"}:
        raise RuntimeError("UMEKO_REPLICA_MODE 必须为 true 或 false")
    model_ca = _load_ca_file(Path(env_path), "MODEL_CA_FILE")
    root = Path(data_root) if data_root is not None else Path(os.getenv("UMEKO_DATA_ROOT") or "server_data")
    if data_root is None and not root.is_absolute():
        root = Path(env_path).resolve().parent / root
    settings = Settings(
        text_model=ModelConfig("unconfigured", "", "https://invalid.unconfigured", ca_file=model_ca),
        context_window=max(1, int(os.getenv("TEXT_MODEL_CONTEXT_WINDOW", "128000"))),
        base_path=normalize_base_path(os.getenv("UMEKO_BASE_PATH", "")),
        admin_base_path=normalize_base_path(os.getenv("UMEKO_ADMIN_BASE_PATH", ""), "UMEKO_ADMIN_BASE_PATH"),
        download=load_download_config(env_path),
        data_root=str(root.resolve()),
        database_url=os.getenv("UMEKO_DATABASE_URL", "").strip() or None,
        registry_managed=True,
        ui_dir=ui_dir or None,
        serve_ui=serve_ui in {"true", "1"},
        replica_mode=replica_mode in {"true", "1"},
        browser_enabled=os.getenv("UMEKO_BROWSER_ENABLED", "false").strip().lower() in {"true", "1"},
        browser_sandbox=os.getenv("UMEKO_BROWSER_SANDBOX", "true").strip().lower() not in {"false", "0"},
        replica_data_volume_id=load_replica_volume_id("UMEKO_REPLICA_DATA_VOLUME_ID"),
        replica_skills_volume_id=load_replica_volume_id("UMEKO_REPLICA_SKILLS_VOLUME_ID"),
        max_subagent_tool_iterations=max(
            1, int(os.getenv("MAX_SUBAGENT_TOOL_ITERATIONS", "24"))
        ),
        max_tool_iterations=max(1, int(os.getenv("MAX_TOOL_ITERATIONS", "32"))),
        public_url=normalize_public_url(os.getenv("UMEKO_PUBLIC_URL", ""),
                                        normalize_base_path(os.getenv("UMEKO_BASE_PATH", ""))),
        task_workers=max(1, int(os.getenv("UMEKO_TASK_WORKERS", "4"))),
        task_queue_limit=max(1, int(os.getenv("UMEKO_TASK_QUEUE_LIMIT", "100"))),
        task_caller_limit=max(1, int(os.getenv("UMEKO_TASK_CALLER_LIMIT", "20"))),
        task_retention_seconds=max(60, int(os.getenv("UMEKO_TASK_RETENTION_SECONDS", "86400"))),
        tmp_idle_seconds=max(60, int(os.getenv("UMEKO_TMP_IDLE_SECONDS", "3600"))),
        machine_idle_seconds=max(60, int(os.getenv("UMEKO_MACHINE_IDLE_SECONDS", "900"))),
        task_timeout_seconds=max(1, int(os.getenv("UMEKO_TASK_TIMEOUT_SECONDS", "3600"))),
    )
    from umeko.host.configuration import LEGACY_MODEL_KEYS, migrate_legacy_models, resolve_provider_settings
    from umeko.host.storage import Store

    if settings.replica_mode and not settings.database_url:
        raise RuntimeError("UMEKO_REPLICA_MODE 需要 PostgreSQL")
    store = Store.from_settings(settings)
    # 旧安装首次迁移；注册表已有配置时，不再读取 .env 凭据作为运行时回退。
    if store.config().get("LEGACY_MODEL_CONFIG_MIGRATED") != "1":
        legacy = {k: os.getenv(k, v) for k, v in dotenv_values(env_path).items() if k in LEGACY_MODEL_KEYS}
        legacy.update({k: os.environ[k] for k in LEGACY_MODEL_KEYS if k in os.environ})
        migrate_legacy_models(store, legacy)
        store.set_config({"LEGACY_MODEL_CONFIG_MIGRATED": "1"})
    return resolve_provider_settings(settings, store)


# ---- 管理面可在线修改的配置键（存 Store.app_config，优先级高于 .env） ----

CONFIGURABLE_KEYS = (
    "TEXT_MODEL_CONTEXT_WINDOW", "MAX_TOOL_ITERATIONS",
)
SECRET_KEYS = frozenset()


def apply_overrides(settings: Settings, overrides: dict[str, str]) -> Settings:
    """把 DB 覆盖层应用到 Settings（frozen dataclass，返回新实例）。

    地址、密钥、代理与视觉能力仅来自 Provider 注册表。
    """
    o = {
        k: str(v).strip()
        for k, v in overrides.items()
        if k in CONFIGURABLE_KEYS and str(v).strip()
    }
    if "BROWSER_ENABLED" in overrides:
        settings = replace(
            settings, browser_enabled=overrides["BROWSER_ENABLED"] == "true",
            browser_executable_path=overrides.get("BROWSER_EXECUTABLE_PATH", ""),
            browser_obs_key=overrides.get("BROWSER_OBS_KEY", ""),
            browser_sha256=overrides.get("BROWSER_SHA256", ""),
        )
    if not o:
        return settings
    try:
        context_window = int(o.get("TEXT_MODEL_CONTEXT_WINDOW", settings.context_window))
    except (TypeError, ValueError):
        context_window = settings.context_window
    result = replace(
        settings,
        context_window=max(1, context_window),
    )
    # 主 Agent 最大工具轮次：0 = 无限（管理面可配）
    mti = o.get("MAX_TOOL_ITERATIONS")
    if mti is not None:
        try:
            result = replace(result, max_tool_iterations=max(0, int(mti)))
        except ValueError:
            pass  # 非法值忽略，保持原设置
    return result
