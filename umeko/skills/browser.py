"""Bounded, session-local Chromium automation for the main agent."""
from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from importlib import import_module
from importlib.util import find_spec
import logging
from pathlib import Path
import re
from urllib.parse import urlsplit
from uuid import uuid4

from umeko.config import DownloadConfig, normalize_download_host
from umeko.file_operations import bounded_path
from umeko.skills.base import Skill

TOOL_NAME = "playwright_browser"
_ACTIONS = ("open", "snapshot", "click", "fill", "press", "back", "screenshot")
_ROLES = ("button", "link", "textbox", "searchbox", "combobox", "checkbox", "radio", "tab", "menuitem")
_KEYS = ("Enter", "Escape", "ArrowDown", "ArrowUp", "Tab", "Space")
logger = logging.getLogger(__name__)


def _destination(url: str) -> str:
    address = url.strip()
    if not address:
        raise ValueError("请提供要打开的网址。")
    if "://" not in address:
        address = f"https://{address}"
    parts = urlsplit(address)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None or parts.port == 0:
        raise ValueError("请输入不含账号密码的 HTTP 或 HTTPS 网址。")
    normalize_download_host(parts.hostname)
    return address


class BrowserSession:
    def __init__(self, output_root: Path, config: DownloadConfig, *, sandbox: bool,
                 executable: Callable[[], str | None] | None = None):
        self._output_root = output_root
        self._config = config
        self._sandbox = sandbox
        self._executable = executable
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="umeko-browser")
        self._playwright = None
        self._browser = None
        self._page = None
        self._proxy = None

    def tool(self) -> Skill:
        return Skill(
            TOOL_NAME,
            "使用无头 Chromium 操作网页。open 传入 HTTP/HTTPS 地址。snapshot 查看控件和结果。"
            "click、fill、press 按快照的 role 和 name 定位。fill 传 text，press 可用 Enter 提交。"
            "同名控件使用从 0 开始的 index。back 返回上一页，screenshot 保存会话截图。",
            {"type": "object", "properties": {
                "action": {"type": "string", "enum": list(_ACTIONS)},
                "url": {"type": "string", "description": "open 的网址或域名"},
                "role": {"type": "string", "enum": list(_ROLES)},
                "name": {"type": "string", "description": "快照中控件的可访问名称"},
                "text": {"type": "string", "description": "fill 写入控件的文字"},
                "key": {"type": "string", "enum": list(_KEYS)},
                "index": {"type": "integer", "minimum": 0, "maximum": 99},
            }, "required": ["action"], "additionalProperties": False},
            self.perform,
        )

    def perform(self, action, url="", role="", name="", text="", key="", index=None) -> str:
        try:
            if action not in _ACTIONS or (role and role not in _ROLES):
                raise ValueError("浏览器操作或控件角色无效。")
            if action == "press" and key not in _KEYS:
                raise ValueError("按键无效，提交搜索可使用 Enter。")
            if index is not None and (not isinstance(index, int) or isinstance(index, bool) or not 0 <= index <= 99):
                raise ValueError("控件序号必须是 0 到 99 的整数。")
            address = _destination(url) if action == "open" else ""
            control = (role or ("button" if action == "click" else "textbox"), name, index)
            timeout = 360 if self._page is None and self._executable else 27
            result = self._worker.submit(self._perform, action, address, control, text, key).result(timeout=timeout)
        except TimeoutError:
            result = "错误：浏览器操作超时。"
        except (ValueError, RuntimeError) as exc:
            result = f"错误：浏览器操作失败。{exc}"
        return result

    def _ensure_page(self) -> None:
        if self._page is None:
            if find_spec("playwright") is None or find_spec("cryptography") is None:
                raise RuntimeError("服务镜像缺少 browser 可选依赖，请安装 Playwright 和 cryptography。")
            executable_path = self._executable() if self._executable else None
            playwright_api = import_module("playwright.sync_api")
            transport = import_module("umeko.skills.browser_transport")
            self._proxy = transport.BrowserProxy(self._config)
            try:
                self._playwright = playwright_api.sync_playwright().start()
                self._browser = self._playwright.chromium.launch(
                    executable_path=executable_path,
                    headless=True, timeout=10000, chromium_sandbox=self._sandbox,
                    proxy={"server": self._proxy.url, "bypass": "<-loopback>"},
                    args=["--disable-quic", "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
                          f"--ignore-certificate-errors-spki-list={self._proxy.pin}"],
                )
                context = self._browser.new_context(
                    viewport={"width": 1040, "height": 720}, service_workers="block", accept_downloads=False,
                )
                self._page = context.new_page()
                self._page.set_default_timeout(4000)
                self._page.set_default_navigation_timeout(12000)
            except playwright_api.Error as exc:
                self._close()
                missing = re.search(r"error while loading shared libraries: ([a-zA-Z0-9._+-]+)", str(exc))
                reason = "请检查内核版本、操作系统依赖、执行权限和容器沙箱配置。"
                if missing:
                    reason = f"容器缺少系统库 {missing.group(1)}。"
                elif "Executable doesn't exist" in str(exc):
                    reason = "找不到默认内核，请在「服务器文件 → 无头浏览器」指定内核。"
                raise RuntimeError(f"Chromium 启动失败。{reason}") from exc

    def probe(self) -> str:
        """Use the same launch options as a session, without any external navigation."""
        return self._worker.submit(self._probe).result(timeout=30)

    def _probe(self) -> str:
        self._ensure_page()
        playwright_api = import_module("playwright.sync_api")
        try:
            self._page.set_content("<title>UmEkO</title><p>Browser probe</p>")
            title = self._page.title()
        except playwright_api.Error as exc:
            raise RuntimeError("浏览器测试页加载失败。") from exc
        if title != "UmEkO":
            raise RuntimeError("浏览器未能渲染测试页。")
        return self._browser.version

    def _perform(self, action, address, control, text, key):
        self._ensure_page()
        playwright_api = import_module("playwright.sync_api")
        page = self._page
        response = None
        try:
            if action == "open":
                response = page.goto(address, wait_until="domcontentloaded")
            elif action == "back":
                response = page.go_back(wait_until="domcontentloaded")
            elif action in ("click", "fill", "press"):
                self._interact(action, control, text, key)
            result = self._screenshot() if action == "screenshot" else self._snapshot(response)
        except playwright_api.Error as exc:
            host = urlsplit(address or page.url).hostname
            detail = self._proxy.failure(normalize_download_host(host)) if host else None
            network_code = re.search(r"net::ERR_[A-Z0-9_]+", str(exc))
            reason = detail or (network_code.group() if network_code else "请检查页面、控件或访问状态。")
            raise RuntimeError(reason) from exc
        return result

    def _interact(self, action, control, text, key):
        page = self._page
        pages = set(page.context.pages)
        role, name, index = control
        locator = page.get_by_role(role, name=name or None, exact=True)
        if index is not None:
            locator = locator.nth(index)
        if action == "click":
            locator.click()
        elif action == "fill":
            locator.fill(text)
        else:
            locator.press(key)
        new_page = next((tab for tab in reversed(page.context.pages) if tab not in pages), None)
        if new_page is not None:
            self._page = new_page
            new_page.wait_for_load_state("domcontentloaded", timeout=12000)

    def _snapshot(self, response) -> str:
        page = self._page
        current = urlsplit(page.url)
        status = f"\nHTTP {response.status}" if response is not None else ""
        issue = self._proxy.failure(normalize_download_host(current.hostname)) if current.hostname else None
        if issue and response is not None and response.status >= 400:
            return f"错误：{issue}"
        snapshot = page.locator("body").aria_snapshot(timeout=4000)[:16000]
        return f"网址：{page.url}\n标题：{page.title()}{status}\n\n{snapshot}"

    def _screenshot(self) -> str:
        name = f"playwright-{uuid4().hex[:12]}.png"
        path = bounded_path(self._output_root, f"generate/{name}")
        path.parent.mkdir(parents=True, exist_ok=True)
        self._page.screenshot(path=path, timeout=4000)
        return f"截图已保存到 generate/{name}"

    def _close(self) -> None:
        try:
            try:
                if self._browser is not None:
                    self._browser.close()
            finally:
                if self._playwright is not None:
                    self._playwright.stop()
        finally:
            if self._proxy is not None:
                self._proxy.close()
            self._page = self._browser = self._playwright = self._proxy = None

    def close(self) -> None:
        try:
            with suppress(RuntimeError):
                self._worker.submit(self._close).result(timeout=4)
        except TimeoutError:
            logger.debug("Chromium cleanup will finish in its worker thread")
        finally:
            self._worker.shutdown(wait=False)
