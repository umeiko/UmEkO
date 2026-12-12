"""Global dispatch, personal grants, both Agent roles, persistence and machine submissions."""
import json
import time
from dataclasses import replace
from types import SimpleNamespace

from fastapi.testclient import TestClient
from openai.types.chat import ChatCompletionMessage
import pytest

from umeko.agent import UmekoAgent
from umeko.config import ModelConfig, Settings
from umeko.host.storage import Store
from umeko.llm import LLMClient
from umeko.server.admin import create_admin_app
from umeko.server.app import create_app
from umeko.skills import build_file_tools
from umeko.skills.browser import BrowserSession
from umeko.tool_catalog import CONFIGURABLE_TOOLS, REQUIRED_TOOLS

REAL_CHAT = UmekoAgent.chat


@pytest.fixture(params=[
    ("", ""),
    ("/teams/docs/umeko", ""),
    ("", "/operations/console"),
    ("/teams/docs/umeko", "/operations/console"),
])
def access(tmp_path, request):
    user_prefix, admin_prefix = request.param
    settings = Settings(ModelConfig("fixture", "fixture-only", "http://unused.invalid"),
                        base_path=user_prefix, admin_base_path=admin_prefix)
    app = create_app(settings, data_root=tmp_path / "data", workspace_root=tmp_path / "output")
    service, store = app.state.agent_service, app.state.store
    owner = store.create_user("tool-user", "fixture-password")
    manager = store.create_user("tool-admin", "fixture-password", "admin")
    other = store.create_user("other-user", "fixture-password")
    admin_app = create_admin_app(settings, service, store)
    with TestClient(app) as user, TestClient(admin_app) as admin:
        admin.post(admin_prefix + "/admin/login", json={"username": manager["username"], "password": "fixture-password"}).raise_for_status()
        yield SimpleNamespace(user=user, admin=admin, app=app, service=service, store=store, owner=owner, other=other,
                              api=admin_prefix + "/admin/v1", prefix=user_prefix)


def test_global_dispatch_personal_grants_and_roles(access):
    e = access
    tools = e.admin.get(e.api + "/tools").json()["tools"]
    assert {t["name"] for t in tools} == CONFIGURABLE_TOOLS | REQUIRED_TOOLS
    assert all(t["enabled"] for t in tools)
    state = e.service.create_session(user_id=e.owner["id"])
    assert "write_file" in state.agent._skills and "fetch_url" in state.agent._subagent._skills
    e.admin.put(e.api + "/tools/write_file", json={"enabled": False}).raise_for_status()
    args = json.dumps({"path": "blocked.txt", "content": "must not write"})
    assert "权限" in state.agent._execute("write_file", args)
    assert "权限" in state.agent._subagent._execute("write_file", args)
    assert not (state.root / "generate/blocked.txt").exists()
    fresh = e.service.create_session(user_id=e.owner["id"])
    assert "write_file" not in fresh.agent._skills and "write_file" not in fresh.agent._subagent._skills
    url = e.api + f"/users/{e.owner['id']}/tool-access"
    assert e.admin.get(url).json()["allowed_tool_names"] is None
    e.admin.put(url, json={"allowed_tool_names": ["write_file", "fetch_url"]}).raise_for_status()
    granted = e.service.create_session(user_id=e.owner["id"])
    assert set(granted.agent._skills) == set(granted.agent._subagent._skills) == {"write_file", "fetch_url"}
    ordinary = e.service.create_session(user_id=e.other["id"])
    assert "write_file" not in ordinary.agent._skills
    e.admin.put(url, json={"allowed_tool_names": []}).raise_for_status()
    denied = e.service.create_session(user_id=e.owner["id"])
    assert not denied.agent._skills and not denied.agent._subagent._skills
    e.admin.put(url, json={"allowed_tool_names": None}).raise_for_status()
    assert "fetch_url" in e.store.effective_tool_names(e.owner["id"])
    assert "write_file" not in e.store.effective_tool_names(e.owner["id"])


def test_browser_dispatch_applies_to_new_sessions_and_respects_revocation(tmp_path):
    base = Settings(ModelConfig("fixture", "fixture-only", "http://unused.invalid"))
    disabled = create_app(base, data_root=tmp_path / "disabled")
    enabled = create_app(replace(base, browser_enabled=True), data_root=tmp_path / "enabled")
    name = "playwright_browser"
    for app, expected in ((disabled, False), (enabled, True)):
        service, store = app.state.agent_service, app.state.store
        owner = store.create_user("browser-user", "fixture-password")
        first = service.create_session(user_id=owner["id"])
        second = service.create_session(user_id=owner["id"])
        assert (name in first.agent._skills) == (name in second.agent._skills) == expected
        assert name not in second.agent._subagent._skills
        store.set_tool_dispatch(name, False)
        assert "权限" in second.agent._execute(name, '{"action":"snapshot"}')
        fresh = service.create_session(user_id=owner["id"])
        assert name not in fresh.agent._skills
        service.evict_all_sessions()


def test_next_run_rebuilds_existing_session_after_permissions_change(access, monkeypatch):
    e = access
    state = e.service.create_session(user_id=e.owner["id"])
    seen = []
    def chat(agent, prompt, images=None):
        seen.append(set(agent._skills))
        return "controlled reply"
    monkeypatch.setattr(UmekoAgent, "chat", chat)
    e.store.set_user_tool_access(e.owner["id"], ["list_dir"])
    run = e.service.create_run(state.id, "continue", [])
    for _ in range(200):
        if run.finished:
            break
        time.sleep(.01)
    assert run.status == "completed" and seen == [{"list_dir"}]
    e.service.evict_session(state.id)
    restored = e.service.get_session(state.id)
    assert set(restored.agent._skills) == {"list_dir"}
    assert set(restored.agent._subagent._skills) == {"list_dir"}


def test_management_auth_validation_and_persistence(access):
    e = access
    url = e.api + f"/users/{e.owner['id']}/tool-access"
    with TestClient(e.admin.app) as anonymous:
        assert anonymous.get(e.api + "/tools").status_code == 401
        assert anonymous.put(url, json={"allowed_tool_names": []}).status_code == 401
    assert e.user.get(e.prefix + "/admin/v1/tools").status_code == 404
    assert e.admin.put(e.api + "/tools/unknown", json={"enabled": False}).status_code == 404
    assert e.admin.put(e.api + "/tools/submit_results", json={"enabled": False}).status_code == 400
    assert e.admin.put(e.api + "/tools/list_dir", json={"enabled": "false"}).status_code == 422
    assert e.admin.put(url, json={"allowed_tool_names": ["unknown"]}).status_code == 400
    assert e.admin.put(url, json={"allowed_tool_names": ["submit_results"]}).status_code == 400
    assert e.admin.put(url, json={}).status_code == 422
    e.admin.put(e.api + "/tools/fetch_url", json={"enabled": False}).raise_for_status()
    e.admin.put(url, json={"allowed_tool_names": ["fetch_url"]}).raise_for_status()
    store = Store(e.store.path)
    assert store.effective_tool_names(e.owner["id"]) == {"fetch_url", "submit_results"}
    assert "fetch_url" not in store.effective_tool_names(e.other["id"])


def test_catalog_matches_native_tool_implementations(access):
    state = access.service.create_session(user_id=access.owner["id"])
    tools = build_file_tools(state.session, SimpleNamespace(add=lambda p: ""), vision_llm=object(),
                             command_runner=SimpleNamespace(run=lambda command: ""))
    browser = BrowserSession(state.root, state.agent.settings.download, sandbox=True)
    try:
        names = {tool.name for tool in tools} | {browser.tool().name, "delegate_task", "submit_results"}
        assert names == CONFIGURABLE_TOOLS | REQUIRED_TOOLS
    finally:
        browser.close()


@pytest.mark.parametrize("current_flag", [None, False, True])
def test_fetch_rename_migrates_old_grants_without_reopening_disabled_tool(access, current_flag):
    e = access
    with e.store.connect() as db:
        db.execute("INSERT OR REPLACE INTO tool_dispatch VALUES ('download_url',0)")
        if current_flag is not None:
            db.execute("INSERT OR REPLACE INTO tool_dispatch VALUES ('fetch_url',?)", (int(current_flag),))
        db.execute("INSERT OR REPLACE INTO user_tool_access VALUES (?,?,?)", (e.owner["id"],
                   json.dumps(["download_url", "list_dir", "fetch_url"]), "fixture-time"))
    restarted = Store(e.store.path)
    expected_flag = current_flag if current_flag is not None else False
    tool = next(t for t in restarted.tool_dispatch() if t["name"] == "fetch_url")
    assert tool["enabled"] is expected_flag
    assert "download_url" not in {t["name"] for t in restarted.tool_dispatch()}
    assert restarted.user_tool_access(e.owner["id"])["allowed_tool_names"] == ["fetch_url", "list_dir"]
    assert restarted.effective_tool_names(e.owner["id"]) == REQUIRED_TOOLS | {"fetch_url", "list_dir"}
    assert ("fetch_url" in restarted.effective_tool_names(e.other["id"])) is expected_flag
    assert Store(e.store.path).user_tool_access(e.owner["id"]) == restarted.user_tool_access(e.owner["id"])
    with restarted.connect() as db:
        assert db.execute("SELECT 1 FROM tool_dispatch WHERE name='download_url'").fetchone() is None


def test_fetch_legacy_calls_share_current_authorization_and_are_not_disclosed(access):
    e = access
    state = e.service.create_session(user_id=e.owner["id"])
    for agent in (state.agent, state.agent._subagent):
        assert "fetch_url" in agent._skills and "download_url" not in agent._skills
        agent._skills["fetch_url"] = replace(agent._skills["fetch_url"], handler=lambda **kwargs: "controlled fetch result")
        for name in ("fetch_url", "download_url"):
            assert agent._execute(name, '{"url":"https://docs.example.test/guide"}') == "controlled fetch result"
    assert "download_url" not in {t["function"]["name"] for t in state.agent._tools}
    child = state.agent._subagent
    assert "无权" in child._execute("download_url", '{}', allowed_tools=set())
    assert child._execute("download_url", '{}', allowed_tools={"fetch_url"}) == "controlled fetch result"
    # Legacy management requests also update the canonical permission, never a separate switch.
    response = e.admin.put(e.api + "/tools/download_url", json={"enabled": False})
    assert response.status_code == 200 and response.json()["name"] == "fetch_url"
    for agent in (state.agent, child):
        for name in ("fetch_url", "download_url"):
            assert "权限" in agent._execute(name, '{}')
    url = e.api + f"/users/{e.owner['id']}/tool-access"
    granted = e.admin.put(url, json={"allowed_tool_names": ["download_url", "fetch_url"]})
    assert granted.json()["allowed_tool_names"] == ["fetch_url"]
    assert state.agent._execute("download_url", '{}') == "controlled fetch result"
    e.admin.put(url, json={"allowed_tool_names": []}).raise_for_status()
    assert "权限" in state.agent._execute("download_url", '{}')


def test_working_notes_use_only_general_file_tools(access):
    e = access
    state = e.service.create_session(user_id=e.owner["id"])
    retired = {"read_working_doc", "write_working_doc"}
    assert retired.isdisjoint({t["name"] for t in e.admin.get(e.api + "/tools").json()["tools"]})
    assert retired.isdisjoint(state.agent._skills)
    assert retired.isdisjoint(state.agent._subagent._skills)
    assert retired.isdisjoint(t["function"]["name"] for t in state.agent._tools)
    for name in retired:
        assert e.admin.put(e.api + "/tools/" + name, json={"enabled": True}).status_code == 404
        assert e.admin.put(e.api + f"/users/{e.owner['id']}/tool-access",
                           json={"allowed_tool_names": [name]}).status_code == 400
    path = "generate/working_doc.md"
    result = state.agent._execute("write_file", json.dumps({"path": path, "content": "Saved task progress"}))
    assert "已写入" in result
    assert "Saved task progress" in state.agent._execute("read_document", json.dumps({"path": path}))
    for name, args in [("write_working_doc", {"content": "must not replace"}), ("read_working_doc", {})]:
        assert "已移除" in state.agent._execute(name, json.dumps(args))
    assert (state.root / path).read_text(encoding="utf-8") == "Saved task progress"
    e.store.add_tool_event(state.id, "main", "write_working_doc", '{"content":"Earlier notes"}', "Saved earlier")
    assert e.store.tool_events(state.id)[-1]["name"] == "write_working_doc"


@pytest.mark.parametrize("remaining", [[], ["list_dir"]])
def test_retired_grants_do_not_expand_access_or_fall_back_to_global(access, remaining):
    e = access
    original = ["write_working_doc", *remaining, "read_working_doc"]
    with e.store.connect() as db:
        db.execute("INSERT OR REPLACE INTO user_tool_access VALUES (?,?,?)",
                   (e.owner["id"], json.dumps(original), "fixture-time"))
        db.execute("INSERT OR REPLACE INTO tool_dispatch VALUES ('write_working_doc',1)")
    e.store.set_tool_dispatch("write_file", False)
    url = e.api + f"/users/{e.owner['id']}/tool-access"
    data = e.admin.get(url).json()
    assert data["allowed_tool_names"] == remaining
    assert set(data["retired_tool_names"]) == {"write_working_doc", "read_working_doc"}
    assert e.store.effective_tool_names(e.owner["id"]) == REQUIRED_TOOLS | set(remaining)
    state = e.service.create_session(user_id=e.owner["id"])
    assert set(state.agent._skills) == set(remaining)
    assert "权限" in state.agent._execute("write_file", '{"path":"must-not-exist.md","content":"no"}')
    assert not (state.root / "generate/must-not-exist.md").exists()
    # Deliberate administrator selection, not an automatic broadening of old grants.
    e.admin.put(url, json={"allowed_tool_names": ["read_document"]}).raise_for_status()
    assert e.admin.get(url).json()["retired_tool_names"] == []
    assert Store(e.store.path).effective_tool_names(e.owner["id"]) == REQUIRED_TOOLS | {"read_document"}
    with e.store.connect() as db:
        assert json.loads(db.execute("SELECT allowed_tool_names FROM user_tool_access WHERE user_id=?",
                                     (e.owner["id"],)).fetchone()[0]) == ["read_document"]


def test_script_discovery_obeys_global_and_user_tool_permissions(access):
    e = access
    state = e.service.create_session(user_id=e.owner["id"])
    assert "list_skill_script" in state.agent._skills
    args = json.dumps({"pack": "doc-image-qc"})
    e.admin.put(e.api + "/tools/list_skill_script", json={"enabled": False}).raise_for_status()
    assert "权限" in state.agent._execute("list_skill_script", args)
    assert "list_skill_script" not in e.service.create_session(user_id=e.owner["id"]).agent._skills
    e.admin.put(e.api + f"/users/{e.owner['id']}/tool-access",
                json={"allowed_tool_names": ["list_skill_script"]}).raise_for_status()
    granted = e.service.create_session(user_id=e.owner["id"])
    result = json.loads(granted.agent._execute("list_skill_script", args))
    assert result["pack"] == "doc-image-qc" and result["scripts"]


@pytest.mark.parametrize("machine_app", ["", "/teams/docs/umeko"], indirect=True)
def test_machine_submission_survives_all_optional_tools_disabled(machine_client, monkeypatch):
    client, app, account, _ = machine_client
    for name in CONFIGURABLE_TOOLS:
        app.state.store.set_tool_dispatch(name, False)
    def llm_chat(llm, messages, tools, **kwargs):
        assert {t["function"]["name"] for t in tools} == {"submit_results"}
        return ChatCompletionMessage(role="assistant", tool_calls=[{"id": "submit", "type": "function", "function": {
            "name": "submit_results", "arguments": json.dumps({"text": "No optional tools needed", "files": []})}}])
    monkeypatch.setattr(UmekoAgent, "chat", REAL_CHAT)
    monkeypatch.setattr(LLMClient, "chat_with_tools_stream", llm_chat)
    base = app.state.agent_service.settings.base_path + "/agent/fixture/v1/tasks"
    headers = {"Authorization": "Bearer " + account["token"]}
    tid = client.post(base, headers=headers, json={"prompt": "answer"}).json()["id"]
    for _ in range(200):
        task = client.get(base + "/" + tid, headers=headers).json()
        if task["status"] in {"completed", "failed"}:
            break
        time.sleep(.01)
    assert task["status"] == "completed", task
    results = client.get(base + f"/{tid}/results", headers=headers).json()
    assert results["text"] == "No optional tools needed" and results["files"] == []
