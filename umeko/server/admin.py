"""管理面（L3）：独立 FastAPI app，仅监听管理端口，与用户面完全分离。

用户面 app 中不存在任何 /admin 路由——隐藏靠的是端口分离 + 回环/内网绑定，
而不是藏路径。管理页资源与 API 只由本 app 提供。

功能：用户管理（列表/新建/重置密码/角色/删除）、Session 管理（按用户列出/
删除，含内存态驱逐）、Provider/Model 配置（DB 覆盖层，改后驱逐全部在线
Session 即时生效）。
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Request, Response, Query
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from umeko import __version__
from umeko.host.identities import A2A_SSE_KEEPALIVE, SCOPES

from umeko.config import Settings, normalize_base_path
from umeko.host.service import AgentService
from umeko.host.storage import Store
from umeko.server.admin_browser import mount_admin_browser
from umeko.server.admin_files import mount_admin_files
from umeko.server.admin_workspace_cleanup import mount_workspace_controls
from umeko.server.build_info import BuildInfo, current_build
from umeko.skillpacks import parse_skill_pack_text
from umeko.skill_layout import entries as skill_entries, entry_path, member_path, file_metadata, slug

ADMIN_COOKIE = "umeko_admin"
SECRET_MASK = "********"


class _SkillApprovalIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class _SkillTrustItem(_SkillApprovalIn):
    pack: str = Field(min_length=1, max_length=120)
    member: str = Field(min_length=1, max_length=500)


class _SkillTrustBatchIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["approve", "revoke"]
    items: list[_SkillTrustItem] = Field(min_length=1, max_length=200)


TEMPLATE_SCRIPT = """#!/usr/bin/env python
\""\"UMEKO 技能包脚本模板（统一契约）

- stdin  : {"args": {...}, "workdir": "<产物目录绝对路径>", "session_root": "<Session根绝对路径>"}
- stdout : 一行 JSON {"ok": true, "result": "给模型的结论", "files": ["产物相对路径"]}
- stderr : 逐行进度文本（实时展示给用户）
- 参数先按 SKILL_SCRIPT.input_schema 校验。业务失败可返回 error 对象，字段为 code、field、message、hint。
- 约束：不联网、不读密钥、只写 workdir/session_root 内；超时（默认60s）会被强杀
\"\""

import json
import sys
from pathlib import Path

SKILL_SCRIPT = {
    "description": "技能脚本模板：返回传入的参数，不生成文件。请与脚本逻辑一同维护此契约。",
    "usage": "通过 run_skill_script 调用；args 是 JSON 对象字符串。",
    "input_schema": {"type": "object", "properties": {}},
    "outputs": ["stdout JSON：ok/result/files；模板的 files 为空数组"],
    "example_args": {},
}


def main():
    payload = json.loads(sys.stdin.read() or "{}")
    args = payload.get("args", {})
    workdir = Path(payload.get("workdir", "."))

    # TODO: 你的确定性逻辑
    result = f"收到参数: {args}"
    print(json.dumps({"ok": True, "result": result, "files": []}, ensure_ascii=False))


if __name__ == "__main__":
    main()
"""


class _Login(BaseModel):
    username: str
    password: str


class _UserCreate(BaseModel):
    username: str
    password: str
    role: str = "user"


class _PasswordSet(BaseModel):
    password: str


class _RoleSet(BaseModel):
    role: str


class _UserModelAccessIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    allowed_provider_ids: list[str] | None
    allowed_model_ids: list[str] | None


class _ToolDispatchIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: StrictBool


class _UserToolAccessIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    allowed_tool_names: list[str] | None


class _DefaultSkillIn(BaseModel):
    content: str = Field(min_length=1, max_length=200_000)


class _ScriptTestIn(BaseModel):
    args: str = "{}"
    timeout: int = 10


class _RuntimeConfigIn(BaseModel):
    max_tool_iterations: int | None = None  # None=清空回默认；0=无限


class _ProviderIn(BaseModel):
    name: str
    base_url: str
    api_key: str
    proxy: str | None = None


class _ProviderPatch(BaseModel):
    name: str | None = None
    base_url: str | None = None
    api_key: str | None = None
    proxy: str | None = None


class _ModelIn(BaseModel):
    name: str
    vision: bool = False
    max_concurrent_requests: int = Field(default=0, ge=0, strict=True)
    user_enabled: bool = Field(default=True, strict=True)


class _ModelPatch(BaseModel):
    name: str | None = None
    vision: bool | None = None
    max_concurrent_requests: int | None = Field(default=None, ge=0, strict=True)
    user_enabled: bool | None = Field(default=None, strict=True)


class _ActiveModelIn(BaseModel):
    model_id: str


class _ImportIn(BaseModel):
    document: dict


class _ServiceAccountIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    scopes: list[str] = Field(default_factory=lambda: sorted(SCOPES))
    expires_days: int = Field(default=90, ge=1, le=3650)
    max_concurrent_tasks: int = Field(default=0, ge=0, le=2_147_483_647, strict=True)


class _ServiceAccountPatch(BaseModel):
    enabled: bool | None = None
    rotate: bool = False
    expires_days: int = Field(default=90, ge=1, le=3650)
    max_concurrent_tasks: int | None = Field(default=None, ge=0, le=2_147_483_647, strict=True)


class _ServiceAccessIn(BaseModel):
    auth_mode: Literal["required", "anonymous"] | None = None
    a2a_sse_keepalive: StrictBool | None = None


class _ServiceAccessView(BaseModel):
    auth_mode: Literal["required", "anonymous"]
    a2a_sse_keepalive: bool


class _AgentIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    slug: str = Field(min_length=1, max_length=63)
    name: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1, max_length=10000)
    version: str = __version__
    system_prompt: str = Field(default="", max_length=100000)
    default_model_id: str | None = None
    default_vision_model_id: str | None = None
    disclosed_model_ids: list[str] | None = None
    skill_names: list[str] = Field(default_factory=list)
    enabled: bool = True
    documentationUrl: str | None = None
    iconUrl: str | None = None
    provider: dict | None = None
    group_name: str | None = Field(default=None, max_length=80)


class _AgentGroupModelsPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    group_name: str = Field(max_length=80)
    default_model_id: str | None = None
    default_vision_model_id: str | None = None


def create_admin_app(settings: Settings, service: AgentService, store: Store, public_url: str | None = None) -> FastAPI:
    from umeko.server.guide import add_guide
    from umeko.server.ui import mount_ui, render_ui, ui_directory
    ui_dir = ui_directory(settings)
    base_path = normalize_base_path(settings.admin_base_path, "UMEKO_ADMIN_BASE_PATH")
    app = FastAPI(
        title="Umeko Admin",
        root_path=base_path,
        docs_url=None, redoc_url=None, openapi_url=None,  # 接口规范由受鉴权的管理路由提供
    )
    add_guide(app)

    @app.middleware("http")
    async def authenticate_admin(request: Request, call_next):
        path = request.scope["path"]
        root_path = request.scope.get("root_path", "")
        if root_path and (path == root_path or path.startswith(root_path + "/")):
            path = path[len(root_path):] or "/"
        if path.startswith("/admin/v1/"):
            user = store.user_for_token(request.cookies.get(ADMIN_COOKIE))
            if user is None or user.get("role") != "admin":
                return JSONResponse({"detail": "需要管理员登录"}, status_code=401)
            request.state.admin = user
        return await call_next(request)

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def admin_page() -> HTMLResponse:
        from umeko.server.guide import guide_url
        return HTMLResponse(render_ui("admin.html", base_path,
                                      guide_url=guide_url(settings.public_url or public_url, base_path), directory=ui_dir))

    @app.get("/health")
    def health() -> dict:
        if service.replicas and not service.replicas.ready():
            raise HTTPException(503, "副本尚未就绪")
        return {"status": "ok", "role": "admin"}

    @app.post("/admin/login")
    def login(payload: _Login, response: Response) -> dict:
        user = store.authenticate(payload.username, payload.password)
        if user is None or user.get("role") != "admin":
            raise HTTPException(401, "用户名或密码错误，或该账号不是管理员")
        response.set_cookie(
            ADMIN_COOKIE, store.issue_token(user["id"]),
            httponly=True, samesite="lax", secure=False, max_age=7 * 86400,
            path=base_path or "/",
        )
        return {"id": user["id"], "username": user["username"]}

    @app.post("/admin/logout", status_code=204)
    def logout(request: Request, response: Response) -> None:
        store.revoke_token(request.cookies.get(ADMIN_COOKIE))
        response.delete_cookie(ADMIN_COOKIE, path=base_path or "/")

    # ---------- 用户管理 ----------

    @app.get("/admin/v1/me")
    def me(request: Request) -> dict:
        return request.state.admin

    @app.get("/admin/v1/version", tags=["monitoring"])
    def deployed_version(response: Response) -> BuildInfo:
        response.headers["Cache-Control"] = "no-store"
        return current_build()

    @app.get("/admin/v1/resources", tags=["monitoring"])
    def resources() -> dict:
        return service.resource_monitor.snapshot()

    mount_workspace_controls(app, service)
    mount_admin_files(app, service)
    mount_admin_browser(app, service)

    @app.get("/admin/v1/service-accounts", tags=["service access"])
    def service_accounts() -> dict:
        return {"accounts": service.identity_store.list(), "scopes": sorted(SCOPES),
                "auth_mode": service.identity_store.auth_mode()}

    @app.get("/admin/v1/service-access", response_model=_ServiceAccessView, tags=["service access"])
    def service_access() -> dict:
        return {"auth_mode": service.identity_store.auth_mode(),
                "a2a_sse_keepalive": store.config().get(A2A_SSE_KEEPALIVE) != "false"}

    @app.put("/admin/v1/service-access", response_model=_ServiceAccessView, tags=["service access"])
    def update_service_access(payload: _ServiceAccessIn) -> dict:
        updates = {}
        if payload.auth_mode is not None:
            updates["SERVICE_AUTH_MODE"] = payload.auth_mode
        if payload.a2a_sse_keepalive is not None:
            updates[A2A_SSE_KEEPALIVE] = str(payload.a2a_sse_keepalive).lower()
        if updates:
            store.set_config(updates)
        return service_access()

    def agent_public_base(agent_slug: str) -> str:
        base = settings.public_url or public_url or ("http://127.0.0.1:8000" + settings.base_path)
        return base + "/agent/" + agent_slug

    def agent_view(definition):
        base = agent_public_base(definition["slug"])
        return {**definition, "endpoints": {"agent_card": base + "/.well-known/agent-card.json",
                "a2a": base + "/a2a", "mcp": base + "/mcp", "tasks": base + "/v1/tasks"}}

    @app.get("/admin/v1/agents", tags=["agents"])
    def agents() -> dict:
        skills = []
        for item in store.default_skills():
            pack = parse_skill_pack_text(item["content"])
            if pack:
                skills.append({"filename": item["name"], "name": pack.name,
                               "description": pack.description, "enabled": bool(item["enabled"])})
        return {"agents": [agent_view(item) for item in service.agent_registry.list()], "skills": skills, "default_version": __version__,
                "public_url_configured": bool(settings.public_url),
                "active_model_id": (store.active_model() or {}).get("model_id"),
                "models": [{"id": model["id"], "name": model["name"], "provider": provider["name"], "vision": bool(model["vision"])}
                           for provider in store.list_providers() for model in provider["models"]]}

    @app.post("/admin/v1/agents", status_code=201, tags=["agents"])
    def create_agent(payload: _AgentIn) -> dict:
        try:
            return agent_view(service.agent_registry.save(payload.model_dump(exclude_none=True)))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.patch("/admin/v1/agent-groups/models", tags=["agents"])
    def update_agent_group_models(payload: _AgentGroupModelsPatch) -> dict:
        try:
            count = service.agent_registry.set_group_models(
                payload.group_name, payload.model_dump(exclude={"group_name"}, exclude_unset=True),
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if count == 0:
            raise HTTPException(404, "分组中没有智能体")
        return {"updated": count}

    @app.put("/admin/v1/agents/{agent_id}", tags=["agents"])
    def update_agent(agent_id: str, payload: _AgentIn) -> dict:
        try:
            return agent_view(service.agent_registry.save(payload.model_dump(exclude_none=True), agent_id))
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.get("/admin/v1/agents/{agent_id}", tags=["agents"])
    def get_agent(agent_id: str) -> dict:
        try:
            return agent_view(service.agent_registry.get(agent_id))
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.delete("/admin/v1/agents/{agent_id}", status_code=204, tags=["agents"])
    def delete_agent(agent_id: str) -> None:
        try:
            service.agent_registry.delete(agent_id)
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/admin/v1/agents/{agent_id}/card", tags=["agents"])
    def managed_agent_card(agent_id: str) -> dict:
        try:
            definition = service.agent_registry.get(agent_id)
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        base = agent_public_base(definition["slug"])
        return {"card": service.agent_card.render(base, service.identity_store.auth_mode(), definition),
                "public_url": base + "/.well-known/agent-card.json"}

    @app.get("/admin/v1/agents/{agent_id}/mcp", tags=["agents"])
    async def managed_mcp_disclosure(agent_id: str) -> dict:
        from umeko.server.protocols import mcp_disclosure
        try:
            definition = service.agent_registry.get(agent_id)
        except KeyError as exc:
            raise HTTPException(404, "智能体不存在") from exc
        return {**await mcp_disclosure(settings, service.task_service),
                "agent_id": definition["id"], "enabled": definition["enabled"],
                "endpoint": agent_view(definition)["endpoints"]["mcp"],
                "auth_mode": service.identity_store.auth_mode()}

    @app.post("/admin/v1/service-accounts", status_code=201, tags=["service access"])
    def create_service_account(payload: _ServiceAccountIn, response: Response) -> dict:
        response.headers["Cache-Control"] = "no-store"
        try:
            return service.identity_store.create(**payload.model_dump())
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.patch("/admin/v1/service-accounts/{account_id}", tags=["service access"])
    def update_service_account(account_id: str, payload: _ServiceAccountPatch, response: Response) -> dict:
        response.headers["Cache-Control"] = "no-store"
        try:
            return service.identity_store.update(account_id, **payload.model_dump())
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.delete("/admin/v1/service-accounts/{account_id}", status_code=204, tags=["service access"])
    def delete_service_account(account_id: str) -> None:
        try:
            service.delete_service_account_admin(account_id)
        except KeyError as exc:
            raise HTTPException(404, "服务账号不存在") from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/admin/v1/tasks", tags=["monitoring"])
    def monitored_tasks() -> list[dict]:
        with store.connect() as db:
            rows = db.execute("SELECT t.id,t.source,t.status,t.created_at,t.updated_at,t.expires_at,t.caller_ip,t.agent_id,"
                              "COALESCE(g.name,'历史入口') AS agent_name,"
                              "CASE WHEN u.kind='anonymous' THEN '免鉴权调用' ELSE COALESCE(a.name,u.username) END AS caller FROM service_tasks t "
                              "JOIN users u ON u.id=t.user_id LEFT JOIN service_accounts a ON a.user_id=t.user_id "
                              "LEFT JOIN agent_definitions g ON g.id=t.agent_id "
                              "ORDER BY t.created_at DESC LIMIT 100").fetchall()
        return [dict(r) for r in rows]

    @app.post("/admin/v1/tasks/{task_id}/cancel", tags=["monitoring"])
    def stop_machine_task(task_id: str) -> dict:
        with store.connect() as db:
            row = db.execute("SELECT user_id,agent_id FROM service_tasks WHERE id=?", (task_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "任务不存在")
        return service.task_service.cancel({"user_id": row["user_id"], "agent_id": row["agent_id"], "scopes": sorted(SCOPES)}, task_id)

    @app.get("/admin/v1/tasks/{task_id}", tags=["monitoring"])
    def inspect_machine_task(task_id: str) -> dict:
        from umeko.server.inspection import task_detail
        try:
            return task_detail(service, task_id)
        except KeyError as exc:
            raise HTTPException(404, "任务不存在") from exc

    @app.get("/admin/v1/tasks/{task_id}/files", tags=["monitoring"])
    def inspect_task_files(task_id: str) -> dict:
        from umeko.server.inspection import task_files
        try:
            return task_files(service, task_id)
        except KeyError as exc:
            raise HTTPException(404, "任务不存在") from exc

    @app.get("/admin/v1/users")
    def users() -> list[dict]:
        return store.list_users()

    @app.post("/admin/v1/users", status_code=201)
    def create_user(payload: _UserCreate) -> dict:
        try:
            return store.create_user(payload.username, payload.password, payload.role)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.put("/admin/v1/users/{user_id}/password", status_code=204)
    def set_password(user_id: str, payload: _PasswordSet) -> None:
        try:
            store.set_password(user_id, payload.password)
        except KeyError as exc:
            raise HTTPException(404, "用户不存在") from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.get("/admin/v1/users/{user_id}/model-access")
    def user_model_access(user_id: str) -> dict:
        """用户模型权限；null 跟随全局下发，空数组不开放，指定列表可单独授权未下发模型；仍需开放对应供应商。"""
        try:
            access = store.user_model_access(user_id)
        except KeyError as exc:
            raise HTTPException(404, "用户不存在") from exc
        return {**access, "providers": [{"id": p["id"], "name": p["name"], "models": p["models"]}
                                          for p in store.list_providers()]}

    @app.put("/admin/v1/users/{user_id}/model-access")
    def set_user_model_access(user_id: str, payload: _UserModelAccessIn) -> dict:
        """保存用户的供应商和模型开放范围，下一轮调用时重新检查。"""
        try:
            return store.set_user_model_access(user_id, **payload.model_dump())
        except KeyError as exc:
            raise HTTPException(404, "用户不存在") from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.get("/admin/v1/tools")
    def tools() -> dict:
        return {"tools": store.tool_dispatch()}

    @app.put("/admin/v1/tools/{name}")
    def set_tool_dispatch(name: str, payload: _ToolDispatchIn) -> dict:
        try:
            return store.set_tool_dispatch(name, payload.enabled)
        except KeyError as exc:
            raise HTTPException(404, "工具不存在") from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.get("/admin/v1/users/{user_id}/tool-access")
    def user_tool_access(user_id: str) -> dict:
        try:
            return {**store.user_tool_access(user_id), "tools": store.tool_dispatch()}
        except KeyError as exc:
            raise HTTPException(404, "用户不存在") from exc

    @app.put("/admin/v1/users/{user_id}/tool-access")
    def set_user_tool_access(user_id: str, payload: _UserToolAccessIn) -> dict:
        try:
            return store.set_user_tool_access(user_id, payload.allowed_tool_names)
        except KeyError as exc:
            raise HTTPException(404, "用户不存在") from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.put("/admin/v1/users/{user_id}/role", status_code=204)
    def set_role(user_id: str, payload: _RoleSet) -> None:
        try:
            store.set_role(user_id, payload.role)
        except KeyError as exc:
            raise HTTPException(404, "用户不存在") from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.delete("/admin/v1/users/{user_id}", status_code=204)
    def delete_user(user_id: str) -> None:
        try:
            service.delete_user_admin(user_id)
        except KeyError as exc:
            raise HTTPException(404, "用户不存在") from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    # ---------- Session 管理 ----------

    @app.get("/admin/v1/users/{user_id}/sessions")
    def user_sessions(user_id: str) -> list[dict]:
        return service.admin_sessions(user_id)

    @app.get("/admin/v1/sessions/{session_id}", tags=["sessions"])
    def inspect_session(session_id: str) -> dict:
        from umeko.server.inspection import session_detail
        try:
            return session_detail(service, session_id)
        except KeyError as exc:
            raise HTTPException(404, "会话不存在") from exc

    @app.delete("/admin/v1/sessions/{session_id}", status_code=204,
                responses={409: {"description": "多副本会话存在执行中的 Run。"}})
    def delete_session(session_id: str) -> None:
        try:
            service.delete_session_admin(session_id)
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/admin/v1/sessions/{session_id}/evict")
    def evict_session(session_id: str) -> dict:
        return {"evicted": service.evict_session(session_id)}

    # ---------- Provider / Model 注册表 ----------

    def _provider_view(p: dict, active_model_id: str | None) -> dict:
        return {
            "id": p["id"], "name": p["name"], "base_url": p["base_url"],
            "proxy": p["proxy"], "api_key": p["api_key"],  # 管理员可见完整 key
            "api_key_set": bool(p["api_key"]),
            "models": [
                {**m, "active": m["id"] == active_model_id} for m in p["models"]
            ],
        }

    @app.get("/admin/v1/providers")
    def list_providers() -> dict:
        active = store.active_model()
        active_id = active["model_id"] if active else None
        return {
            "providers": [
                _provider_view(p, active_id) for p in store.list_providers()
            ],
            "active_model_id": active_id,
            "effective": {
                "text_model": service.settings.text_model.name,
                "text_model_vision": service.settings.text_model_vision,
                "vision_model": (
                    service.settings.vision_model.name
                    if service.settings.vision_model else None
                ),
            },
        }

    @app.post("/admin/v1/providers", status_code=201)
    def create_provider(payload: _ProviderIn) -> dict:
        try:
            return store.create_provider(
                payload.name, payload.base_url, payload.api_key, payload.proxy
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.put("/admin/v1/providers/{provider_id}", status_code=204)
    def update_provider(provider_id: str, payload: _ProviderPatch) -> None:
        fields = payload.model_dump(exclude_none=True)
        if fields.get("api_key") == SECRET_MASK:
            fields.pop("api_key")  # 掩码原样提交 = 不修改
        try:
            store.update_provider(provider_id, **fields)
        except KeyError as exc:
            raise HTTPException(404, "Provider 不存在") from exc

    @app.delete("/admin/v1/providers/{provider_id}", status_code=204)
    def delete_provider(provider_id: str) -> None:
        try:
            store.delete_provider(provider_id)
        except KeyError as exc:
            raise HTTPException(404, "Provider 不存在") from exc

    @app.post("/admin/v1/providers/{provider_id}/models", status_code=201)
    def add_model(provider_id: str, payload: _ModelIn) -> dict:
        try:
            return store.add_model(provider_id, payload.name, payload.vision, payload.max_concurrent_requests, payload.user_enabled)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.put("/admin/v1/models/{model_id}", status_code=204)
    def update_model(model_id: str, payload: _ModelPatch) -> None:
        try:
            store.update_model(model_id, **payload.model_dump(exclude_none=True))
        except KeyError as exc:
            raise HTTPException(404, "模型不存在") from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.delete("/admin/v1/models/{model_id}", status_code=204)
    def delete_model(model_id: str) -> None:
        try:
            store.delete_model(model_id)
        except KeyError as exc:
            raise HTTPException(404, "模型不存在") from exc

    @app.put("/admin/v1/active-model")
    def activate_model(payload: _ActiveModelIn) -> dict:
        """设为当前模型并全员生效（驱逐全部在线 Session）。"""
        try:
            store.set_active_model(payload.model_id)
        except KeyError as exc:
            raise HTTPException(404, "模型不存在") from exc
        return service.reload_config()

    @app.post("/admin/v1/providers/import")
    def import_providers(payload: _ImportIn) -> dict:
        """粘贴 JSON 批量导入；带 active 字段时一并激活并全员生效。"""
        try:
            result = store.import_providers(payload.document)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if result.get("activated"):
            result["applied"] = service.reload_config()
        return result

    # ---------- 默认 Skill（管理员下发，出现在用户的 Skills 列表） ----------

    @app.get("/admin/v1/default-skills")
    def list_default_skills() -> dict:
        # 服务器 skills/ 目录（仓库自带的技能库源文件）：管理员可一键导入，
        # 但不自动下发——是否给用户由管理员决定。
        # dispatch 状态：未导入 / 已启用（下发中）/ 已停用（DB 拷贝存在但停用）；
        # 另标 stale：源文件与 DB 拷贝内容不一致，可重新导入覆盖。
        db_skills = {item["name"]: item for item in store.default_skills()}
        library = []
        lib_dir = service._skills_library_dir()
        if lib_dir.is_dir():
            for pack_name, f in skill_entries(lib_dir).items():
                try:
                    text = f.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError):
                    continue
                if parse_skill_pack_text(text) is None:
                    continue
                identity = pack_name + ".md"
                entry = db_skills.get(identity)
                library.append({
                    "name": identity,
                    "size": len(text),
                    "imported": entry is not None,
                    "enabled": bool(entry["enabled"]) if entry else None,
                    "stale": entry is not None and entry["content"] != text,
                })
        return {
            "skills": [
                {"name": item["name"], "updated_at": item["updated_at"],
                 "size": len(item["content"]), "enabled": bool(item["enabled"])}
                for item in store.default_skills()
            ],
            "library": library,
        }

    @app.post("/admin/v1/default-skills/{name}/toggle")
    def toggle_default_skill(name: str) -> dict:
        """停用/启用：停用后不再下发到新 Session（已播种的不撤回）。"""
        content = store.default_skill(name)
        if content is None:
            raise HTTPException(404, "默认 Skill 不存在")
        current = next(
            (s for s in store.default_skills() if s["name"] == name), None
        )
        enabled = not (current["enabled"] if current else False)
        store.set_default_skill_enabled(name, enabled)
        return {"name": name, "enabled": enabled}

    @app.post("/admin/v1/default-skills/import/{name}", status_code=201)
    def import_default_skill(name: str) -> dict:
        """把服务器 skills/ 目录中的技能文件导入默认 Skill（导入后新 Session 生效）。"""
        clean = Path(name).name
        if clean != name or not clean.endswith(".md"):
            raise HTTPException(400, "名称必须是 xxx.md 形式（不带路径）")
        source = entry_path(service._skills_library_dir(), clean)
        if not source.is_file():
            raise HTTPException(404, f"技能库中不存在：{clean}")
        content = source.read_text(encoding="utf-8")
        try:
            service._validate_resource(content)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        store.upsert_default_skill(clean, content)
        return {"name": clean, "imported": True}

    @app.get("/admin/v1/default-skills/{name}")
    def get_default_skill(name: str) -> dict:
        content = store.default_skill(name)
        if content is None:
            raise HTTPException(404, "默认 Skill 不存在")
        return {"name": name, "content": content}

    @app.put("/admin/v1/default-skills/{name}", status_code=201)
    def upload_default_skill(name: str, payload: _DefaultSkillIn) -> dict:
        """上传/更新默认 Skill；对新 Session 生效（在线 Session 不回填）。"""
        clean = Path(name).name
        if not clean.endswith(".md") or clean != name or "/" in name or "\\" in name:
            raise HTTPException(400, "名称必须是 xxx.md 形式（不带路径）")
        try:
            service._validate_resource(payload.content)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        store.upsert_default_skill(name, payload.content)
        return {"name": name, "updated": True}

    @app.delete("/admin/v1/default-skills/{name}", status_code=204)
    def delete_default_skill(name: str) -> None:
        store.delete_default_skill(name)

    # ---------- 技能包脚本 ----------

    @app.get("/admin/v1/skill-scripts/{pack}")
    def list_skill_scripts(pack: str) -> dict:
        base = service._skills_library_dir()
        try:
            canonical_pack = slug(pack)
            pack_dir = (base / canonical_pack).resolve()
            pack_dir.relative_to(base.resolve())
        except ValueError as exc:
            raise HTTPException(400, "非法包名") from exc
        scripts = []
        if pack_dir.is_dir():
            for f in sorted(pack_dir.rglob("*.py")):
                try:
                    text = f.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError):
                    continue
                scripts.append({"name": f.relative_to(pack_dir).as_posix(), "size": len(text)})
        if service.skill_scripts.enabled:
            scripts = service.skill_scripts.merge_metadata(
                canonical_pack, scripts, service.skill_scripts.revisions(canonical_pack))
            scripts = [{"name": item["name"], "size": item["size"]} for item in scripts]
        return {"pack": pack, "scripts": scripts}

    @app.get("/admin/v1/skill-scripts/{pack}/{script_name:path}")
    def get_skill_script(pack: str, script_name: str) -> dict:
        if service.skill_scripts.enabled:
            try:
                content = service.skill_scripts.read(pack, script_name).decode("utf-8")
            except FileNotFoundError as exc:
                raise HTTPException(404, "脚本不存在") from exc
            except ValueError as exc:
                raise HTTPException(400, "非法路径或编码") from exc
            return {"name": script_name, "content": content}
        base = service._skills_library_dir()
        try:
            target = member_path(base, pack, script_name)
        except ValueError as exc:
            raise HTTPException(400, "非法路径") from exc
        if not target.is_file():
            raise HTTPException(404, "脚本不存在")
        return {"name": script_name, "content": target.read_text(encoding="utf-8")}

    @app.put("/admin/v1/skill-scripts/{pack}/{script_name:path}", status_code=201)
    def put_skill_script(pack: str, script_name: str, payload: _DefaultSkillIn) -> dict:
        """新建/覆盖技能包脚本。内容须可编译（语法检查），防低级错误上线。"""
        base = service._skills_library_dir()
        if "/" in pack or "\\" in pack or ".." in pack:
            raise HTTPException(400, "非法包名")
        clean = script_name
        if not clean.endswith(".py"):
            raise HTTPException(400, "脚本名须为 .py")
        import ast
        try:
            ast.parse(payload.content)
        except SyntaxError as e:
            raise HTTPException(400, f"Python 语法错误：{e}") from e
        try:
            target = member_path(base, pack, clean, create=True)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if service.skill_scripts.enabled:
            try:
                service.skill_scripts.write(pack, clean, payload.content.encode("utf-8"))
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
        else:
            with service.skill_approvals.lock:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(payload.content, encoding="utf-8")
        return {"name": clean, "saved": True}

    @app.delete("/admin/v1/skill-scripts/{pack}/{script_name:path}", status_code=204)
    def delete_skill_script(pack: str, script_name: str) -> None:
        if service.skill_scripts.enabled:
            try:
                service.skill_scripts.write(pack, script_name, None)
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
            return
        base = service._skills_library_dir()
        try:
            target = member_path(base, pack, script_name)
        except ValueError as exc:
            raise HTTPException(400, "非法路径") from exc
        with service.skill_approvals.lock:
            if target.is_file():
                target.unlink()

    # ---------- 技能包成员文件（checks.md 等 read_pack_file 运行时输入） ----------

    _MEMBER_EXTS = {".md", ".markdown", ".json", ".yaml", ".yml", ".txt", ".csv"}

    @app.put("/admin/v1/skill-members/{pack}/{member_name:path}", status_code=201)
    def put_skill_member(pack: str, member_name: str, payload: _DefaultSkillIn) -> dict:
        """新建/覆盖技能包成员文件（文本类；.py 脚本走 skill-scripts 端点）。"""
        if "/" in pack or "\\" in pack or ".." in pack:
            raise HTTPException(400, "非法包名")
        clean = member_name
        if Path(clean).suffix.lower() not in _MEMBER_EXTS:
            raise HTTPException(400, "成员文件须为 .md/.json/.yaml/.txt/.csv（不带路径）")
        try:
            target = member_path(service._skills_library_dir(), pack, clean, create=True)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        with service.skill_approvals.lock:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(payload.content, encoding="utf-8")
        return {"name": clean, "size": len(payload.content)}

    @app.delete("/admin/v1/skill-members/{pack}/{member_name:path}", status_code=204)
    def delete_skill_member(pack: str, member_name: str) -> None:
        base = service._skills_library_dir()
        try:
            target = member_path(base, pack, member_name)
        except ValueError as exc:
            raise HTTPException(400, "非法路径") from exc
        if target.suffix == ".py":
            raise HTTPException(400, "脚本请走 skill-scripts 删除")
        with service.skill_approvals.lock:
            if target.is_file():
                target.unlink()

    # ---------- 运行参数（app_config 覆盖层，当前：最大工具轮次） ----------

    @app.get("/admin/v1/runtime-config")
    def get_runtime_config() -> dict:
        overrides = store.config()
        mti = overrides.get("MAX_TOOL_ITERATIONS")
        return {
            "max_tool_iterations": int(mti) if mti else None,  # None=用默认
        }

    @app.put("/admin/v1/runtime-config")
    def set_runtime_config(payload: _RuntimeConfigIn) -> dict:
        """设置运行参数后立即驱逐全部在线 Session 生效。max_tool_iterations=0 表示无限。"""
        updates = {}
        mti = payload.max_tool_iterations
        if mti is None:
            updates["MAX_TOOL_ITERATIONS"] = ""  # 置空 = 移除覆盖，回到默认
        elif mti >= 0:
            updates["MAX_TOOL_ITERATIONS"] = str(mti)
        else:
            raise HTTPException(400, "max_tool_iterations 不能为负（0=无限，空=默认）")
        for key, value in updates.items():
            store.set_config({key: value})
        result = service.reload_config()
        result["max_tool_iterations"] = (
            "无限" if payload.max_tool_iterations == 0
            else service.settings.max_tool_iterations
        )
        return result

    # ---------- 技能源文件（skills/*.md 直接管理） ----------

    @app.get("/admin/v1/skill-source/{name}")
    def get_skill_source(name: str) -> dict:
        try:
            target = entry_path(service._skills_library_dir(), name)
        except ValueError as exc:
            raise HTTPException(400, "非法路径") from exc
        if not target.is_file():
            raise HTTPException(404, "源文件不存在")
        return {"name": name, "content": target.read_text(encoding="utf-8")}

    @app.put("/admin/v1/skill-source/{name}", status_code=201)
    def put_skill_source(name: str, payload: _DefaultSkillIn) -> dict:
        """新建/覆盖技能库源文件（.md，须带合法 front matter）。"""
        clean = Path(name).name
        if clean != name or not clean.endswith(".md"):
            raise HTTPException(400, "名称须为 xxx.md（不带路径）")
        try:
            service._validate_resource(payload.content)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        base = service._skills_library_dir()
        base.mkdir(parents=True, exist_ok=True)
        target = entry_path(base, clean, create=True)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(payload.content, encoding="utf-8")
        return {"name": clean, "saved": True}

    @app.delete("/admin/v1/skill-source/{name}", status_code=204)
    def delete_skill_source(name: str) -> None:
        try:
            target = entry_path(service._skills_library_dir(), name)
        except ValueError as exc:
            raise HTTPException(400, "非法路径") from exc
        if target.is_file():
            target.unlink()

    @app.get("/admin/v1/skill-library")
    def skill_library_tree() -> dict:
        """技能库树：包（.md + 同名目录脚本/成员文件）。一个 Skill = 文件夹 + 同名 .md。

        成员文件（checks.md 等）是 read_pack_file 的运行时输入，与脚本一同列出并带修改时间。
        """
        base = service._skills_library_dir()

        revisions = service.skill_scripts.revisions()

        def dir_entries(pack_dir):
            scripts, members = [], []
            if pack_dir.is_dir():
                for sf in sorted(pack_dir.rglob("*")):
                    if not sf.is_file():
                        continue
                    if sf.name == "SKILL.md" or "__pycache__" in sf.parts or sf.suffix in {".pyc", ".pyo"}:
                        continue
                    try:
                        member_path(base, pack_dir.name, sf.relative_to(pack_dir).as_posix())
                    except ValueError:
                        continue
                    stat = sf.stat()
                    item = {"name": sf.relative_to(pack_dir).as_posix(), "size": stat.st_size, "mtime": int(stat.st_mtime)}
                    (scripts if sf.suffix == ".py" else members).append(item)
            scripts = service.skill_scripts.merge_metadata(pack_dir.name, scripts, revisions)
            return scripts, members

        packs = []
        if base.is_dir():
            names = set()
            for pack, f in skill_entries(base).items():
                names.add(pack)
                scripts, members = dir_entries(base / pack)
                entry = None
                for item in store.default_skills():
                    if item["name"] == pack + ".md":
                        entry = item
                        break
                packs.append({
                    "name": pack, "md": pack + ".md", "md_size": f.stat().st_size,
                    "files": service.skill_scripts.merge_metadata(pack, file_metadata(base, pack), revisions),
                    "md_mtime": int(f.stat().st_mtime),
                    "scripts": scripts, "members": members,
                    "imported": entry is not None,
                    "enabled": bool(entry["enabled"]) if entry else None,
                    "stale": entry is not None and entry["content"] != f.read_text(encoding="utf-8"),
                })
            # 只有目录没有 md 的（孤儿脚本/成员目录）
            for d in sorted(base.iterdir()):
                if d.is_dir() and d.name not in names:
                    scripts, members = dir_entries(d)
                    if scripts or members:
                        packs.append({
                            "name": d.name, "md": None, "md_size": 0, "md_mtime": None,
                            "scripts": scripts, "members": members,
                            "imported": False, "enabled": None, "stale": False,
                        })
        known = {item["name"] for item in packs}
        for pack in sorted({name for (name, _), r in revisions.items() if r.body is not None} - known):
            scripts, members = dir_entries(base / pack)
            packs.append({"name": pack, "md": None, "md_size": 0, "md_mtime": None,
                          "scripts": scripts, "members": members, "imported": False,
                          "enabled": None, "stale": False})
        return {"packs": packs}

    @app.get("/admin/v1/skill-scripts-template")
    def skill_script_template() -> dict:
        """统一契约的脚本模板（面板可下载/新建时预填）。"""
        return {
            "name": "my_script.py",
            "content": TEMPLATE_SCRIPT,
        }

    @app.get("/admin/v1/skill-security/catalog")
    def skill_security_catalog(q: str = Query("", max_length=200), pack: str = Query("", max_length=120),
            status: Literal["", "trusted", "unlisted", "changed", "revoked", "missing", "invalid"] = "",
            kind: Literal["", "python", "config"] = "", offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=200)) -> dict:
        """分页搜索整个技能库的 Python、config.json 与已保存的可信记录。"""
        try:
            return service.skill_approvals.catalog(q=q, pack=pack, status=status, kind=kind, offset=offset, limit=limit)
        except (OSError, ValueError) as exc:
            raise HTTPException(400, "无法读取技能安全目录") from exc

    @app.get("/admin/v1/skill-security/selection")
    def skill_security_selection(q: str = Query("", max_length=200), pack: str = Query("", max_length=120),
            status: Literal["", "trusted", "unlisted", "changed", "revoked", "missing", "invalid"] = "",
            kind: Literal["", "python", "config"] = "") -> dict:
        """取得全部筛选结果的文件版本快照，用于跨页全选。"""
        try:
            return service.skill_approvals.catalog(q=q, pack=pack, status=status, kind=kind, selection=True)
        except (OSError, ValueError) as exc:
            raise HTTPException(400, "无法读取技能安全目录") from exc

    @app.post("/admin/v1/skill-security/batch")
    def skill_security_batch(payload: _SkillTrustBatchIn, request: Request) -> dict:
        """批量批准或移出可信区；每个文件独立检查版本并报告结果。"""
        try:
            return service.skill_approvals.batch(payload.action, [item.model_dump() for item in payload.items],
                actor=request.state.admin["username"], actor_id=request.state.admin["id"])
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.get("/admin/v1/skill-security/{pack}/{member:path}")
    def skill_security_status(pack: str, member: str) -> dict:
        """查看管理员库当前文件版本是否在可信白名单中。"""
        try:
            return service.skill_approvals.status(pack, member)
        except (OSError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.post("/admin/v1/skill-security/{pack}/{member:path}")
    def approve_skill_file(pack: str, member: str, payload: _SkillApprovalIn, request: Request) -> dict:
        """重算并批准管理员库当前文件版本，不修改旧会话。"""
        try:
            return service.skill_approvals.approve(pack, member, payload.sha256,
                actor=request.state.admin["username"], actor_id=request.state.admin["id"])
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
        except (OSError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.delete("/admin/v1/skill-security/{pack}/{member:path}")
    def revoke_skill_file(pack: str, member: str, payload: _SkillApprovalIn, request: Request) -> dict:
        """移出可信区；阻止已下发版本的后续调用，不改写会话文件。"""
        try:
            return service.skill_approvals.revoke(pack, member, payload.sha256,
                actor=request.state.admin["username"], actor_id=request.state.admin["id"])
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
        except (OSError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.post("/admin/v1/skill-scripts/{pack}/{script_name:path}/test")
    def test_skill_script(pack: str, script_name: str, payload: _ScriptTestIn) -> dict:
        """在隔离环境测试脚本：临时 workdir，超时强杀，返回结果与进度。"""
        import tempfile
        from contextlib import ExitStack
        from umeko.skills.script_runner import run_skill_script
        from umeko.skill_security import ScriptTrust
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as snapshots:
            with service.skill_approvals.lock:
                try:
                    base = snapshots.enter_context(service.skill_scripts.library_snapshot(pack))
                    target = member_path(base, pack, script_name)
                except ValueError as exc:
                    raise HTTPException(400, str(exc)) from exc
                if not target.is_file():
                    raise HTTPException(404, "脚本不存在")
                trust = ScriptTrust(base, Path(tmp) / "trust", revocation_check=service.skill_approvals.check_revocations)
                trust.issue(pack, base, approved_files=service.skill_approvals.approved_files(pack))
            result = run_skill_script(
                pack=pack, script=script_name,
                args=payload.args,
                workdir=Path(tmp), session_root=Path(tmp),
                timeout=min(max(1, payload.timeout), 30),
                directory=base, trust=trust,
            )
        return {"output": result}

    from umeko.server.operations import ErrorLogsMiddleware, add_admin_error_route
    collector = getattr(service, "operations_logs", None)
    add_admin_error_route(app, collector)
    if collector is not None:
        app.add_middleware(ErrorLogsMiddleware, collector=collector)
    mount_ui(app, ui_dir)
    from umeko.server.admin_sql import install_admin_sql
    from umeko.server.admin_automation import add_admin_automation
    install_admin_sql(app, store)
    add_admin_automation(app, base_path)
    return app
