"""Public skill distribution, authenticated discovery and real external admin workflows."""
from contextlib import contextmanager
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time

from fastapi.testclient import TestClient
import httpx
import pytest
import uvicorn

from umeko.config import ModelConfig, Settings
from umeko.host.filebed import AdminFilebed
from umeko.host.obs_checkpoints import ObsObjects
from umeko.server.admin import create_admin_app
from umeko.server.admin_automation import SKILL_ROOT, SKILL_FILES
from umeko.server import build_info
from umeko.archives import archive_members, extract_archive
from umeko.server.app import create_app

SPEC = importlib.util.spec_from_file_location("admin_skill_client", SKILL_ROOT / "scripts/admin_api.py")
client_module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(client_module)


@pytest.fixture(params=["", "/operations/console"])
def admin_pair(tmp_path, request, test_database_url):
    prefix = request.param
    settings = Settings(ModelConfig("fixture", "synthetic-key", "https://models.example.invalid/v1"),
                        base_path="/teams/workbench", admin_base_path=prefix, database_url=test_database_url)
    user = create_app(settings, data_root=tmp_path / "data", workspace_root=tmp_path / "output")
    service, store = user.state.agent_service, user.state.store
    account = store.create_user("automation-admin", "synthetic-password", role="admin")
    ordinary = store.create_user("automation-reader", "synthetic-password")
    admin = create_admin_app(settings, service, store)
    yield user, admin, service, account, ordinary, prefix
    service.run_manager.shutdown()


def test_image_version_is_admin_only_and_uses_packaged_metadata(admin_pair, tmp_path, monkeypatch):
    user, app, _, account, _, prefix = admin_pair
    metadata = tmp_path / "version.json"
    monkeypatch.setattr(build_info, "METADATA", metadata)
    url = prefix + "/admin/v1/version"
    with TestClient(user) as public, TestClient(app) as client:
        assert public.get("/teams/workbench/admin/v1/version").status_code == 404
        assert client.get(url).status_code == 401
        login = {"username": account["username"], "password": "synthetic-password"}
        client.post(prefix + "/admin/login", json=login).raise_for_status()
        assert client.get(url).json()["build_time"] is None
        metadata.write_text(json.dumps({"commit": "a" * 40, "branch": "test-build",
                                        "build_time": "2026-01-01T00:00:00Z", "extra": "private"}))
        result = client.get(url).raise_for_status()
        assert result.headers["cache-control"] == "no-store"
        assert result.json()["commit"] == "a" * 40 and result.json()["branch"] == "test-build"
        assert "extra" not in result.json()
        client.post(prefix + "/admin/logout").raise_for_status()
        assert client.get(url).status_code == 401


def test_download_is_public_but_management_schema_and_operations_require_admin(admin_pair, tmp_path):
    user, app, service, account, ordinary, prefix = admin_pair
    with TestClient(app) as client:
        manifest = client.get(prefix + "/admin/automation").json()
        assert manifest["name"] == "umeko-server-admin"
        assert {item["path"] for item in manifest["files"]} == set(SKILL_FILES)
        archive = client.get(manifest["archive"]["url"])
        assert manifest["archive"]["url"] == prefix + "/admin/automation/skill.zip"
        assert archive.status_code == 200 and archive.headers["content-type"] == "application/zip"
        assert 'filename="umeko-server-admin.zip"' in archive.headers["content-disposition"]
        assert hashlib.sha256(archive.content).hexdigest() == manifest["archive"]["sha256"]
        assert len(archive.content) == manifest["archive"]["size"]
        downloaded = tmp_path / "downloaded.zip"
        downloaded.write_bytes(archive.content)
        assert {item.name.replace("\\", "/") for item in archive_members(downloaded) if not item.directory} == {
            "umeko-server-admin/" + name for name in SKILL_FILES}
        extracted = extract_archive(downloaded)
        for name in SKILL_FILES:
            assert (extracted / name).read_bytes() == (SKILL_ROOT / name).read_bytes()
        for item in manifest["files"]:
            assert item["url"] == prefix + "/admin/automation/skill/" + item["path"]
            result = client.get(item["url"])
            assert result.status_code == 200
            assert hashlib.sha256(result.content).hexdigest() == item["sha256"]
            assert len(result.content) == item["size"]
        assert client.get(prefix + "/admin/automation/skill/not-public.txt").status_code == 404
        assert client.get(prefix + "/admin/v1/openapi.json").status_code == 401
        assert client.put(prefix + "/admin/v1/runtime-config", json={"max_tool_iterations": 3}).status_code == 401
        # A user token, including an ordinary user who signs into the user plane,
        # cannot be promoted by presenting it in the administrator cookie slot.
        token = service.store.issue_token(ordinary["id"])
        client.cookies.set("umeko_admin", token, path=prefix or "/")
        assert client.get(prefix + "/admin/v1/openapi.json").status_code == 401
        client.cookies.clear()
        assert client.post(prefix + "/admin/login", json={"username": account["username"], "password": "synthetic-password"}).status_code == 200
        schema = client.get(prefix + "/admin/v1/openapi.json").json()
        assert schema["servers"] == [{"url": prefix or "/"}]
        assert len(schema["paths"]) > 45
        for path, operations in schema["paths"].items():
            for method, operation in operations.items():
                assert operation["description"] and operation["summary"]
                if path.startswith("/admin/v1/"):
                    assert operation["security"] == [{"umeko_admin": []}]
                    assert "401" in operation["responses"]
                assert operation["x-umeko-automatic-retry"] is False
        assert schema["paths"]["/admin/v1/models/{model_id}"]["put"]["requestBody"]
        upload = schema["paths"]["/admin/v1/server-files/obs/{key}"]["put"]
        assert "application/octet-stream" in upload["requestBody"]["content"]
        assert "反转" in schema["paths"]["/admin/v1/default-skills/{name}/toggle"]["post"]["description"]
        assert "SHA-256" in schema["paths"]["/admin/v1/skill-security/batch"]["post"]["description"]
        client.post(prefix + "/admin/logout")
        assert client.get(prefix + "/admin/v1/openapi.json").status_code == 401
    # Neither admin discovery nor its downloadable client is a user-plane API.
    with TestClient(user) as client:
        for route in ("/admin/automation", "/admin/automation/skill/SKILL.md", "/admin/automation/skill.zip", "/admin/v1/openapi.json"):
            assert client.get("/teams/workbench" + route).status_code == 404


@contextmanager
def running_admin(app, prefix):
    # Uvicorn uses root_path exactly as the production entry. A tiny HTTP
    # gateway strips the configured public prefix once and rejects other paths.
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    with socket.socket() as bound:
        bound.bind(("127.0.0.1", 0))
        port = bound.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", root_path=prefix))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(200):
        if server.started:
            break
        time.sleep(.01)
    if not server.started:
        server.should_exit = True
        thread.join(5)
        raise RuntimeError("Test administrator server failed to start")

    class Gateway(BaseHTTPRequestHandler):
        def do_request(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            if prefix and not self.path.startswith(prefix + "/"):
                self.send_error(404)
                return
            with httpx.Client(trust_env=False) as upstream:
                reply = upstream.request(self.command, f"http://127.0.0.1:{port}" + (self.path[len(prefix):] if prefix else self.path),
                                         content=raw, headers={key: value for key, value in self.headers.items() if key.lower() not in {"host", "connection"}})
            self.send_response(reply.status_code)
            for key, value in reply.headers.multi_items():
                if key.lower() not in {"content-length", "transfer-encoding", "connection"}:
                    self.send_header(key, value)
            self.send_header("Content-Length", str(len(reply.content)))
            self.end_headers()
            self.wfile.write(reply.content)

        do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_request
        def log_message(self, *args):
            pass

    gateway = ThreadingHTTPServer(("127.0.0.1", 0), Gateway)
    worker = threading.Thread(target=gateway.serve_forever, daemon=True)
    worker.start()
    try:
        yield f"http://127.0.0.1:{gateway.server_port}" + prefix
    finally:
        gateway.shutdown()
        gateway.server_close()
        server.should_exit = True
        thread.join(5)


def test_sql_diagnostic_crud_uses_only_the_admin_entry(admin_pair):
    user_app, app, service, account, ordinary, prefix = admin_pair
    path = "/admin/v1/diagnostics/sql"
    service.store.save_session("sql-session", ordinary["id"], "SQL fixture")
    query = {"sql": "SELECT id, content FROM messages WHERE session_id = ? ORDER BY id LIMIT 1",
             "params": ["sql-session"]}
    with TestClient(user_app) as user:
        assert user.post("/teams/workbench" + path, json=query).status_code == 404

    with running_admin(app, prefix) as base, httpx.Client(trust_env=False) as client:
        url = base + path
        assert client.get(url).status_code == 401
        assert client.post(url, json=query).status_code == 401
        client.cookies.set("umeko_admin", service.store.issue_token(ordinary["id"]), path=prefix or "/")
        assert client.post(url, json=query).status_code == 401
        client.cookies.clear()
        client.post(base + "/admin/login", json={"username": account["username"],
                                                "password": "synthetic-password"}).raise_for_status()
        spec = client.get(base + "/admin/v1/openapi.json").json()["paths"][path]
        assert spec["get"]["security"] == spec["post"]["security"] == [{"umeko_admin": []}]
        catalog = client.get(url).raise_for_status().json()
        assert catalog["backend"] == service.store.backend
        assert catalog["tables"]["messages"]["writable"] is True
        assert "password_hash" not in catalog["tables"]["users"]["columns"]
        if prefix:
            origin = base.removesuffix(prefix)
            for wrong in (path, "/teams/workbench" + path, prefix + "-extra" + path):
                assert client.post(origin + wrong, json=query).status_code == 404

        def execute(sql, *params):
            return client.post(url, json={"sql": sql, "params": params}).raise_for_status().json()

        content = "有引号 ' 与问号 ? 的合成数据;"
        assert execute("INSERT INTO messages (session_id, role, content, created_at) VALUES (?, ?, ?, ?)",
                       "sql-session", "user", content, "2026-01-01T00:00:00+00:00")["affected_rows"] == 1
        row, = client.post(url, json=query).raise_for_status().json()["rows"]
        assert row["content"] == content
        assert execute("UPDATE messages SET content = ? WHERE id = ?", "edited", row["id"])["affected_rows"] == 1
        assert service.store.messages("sql-session")[0]["content"] == "edited"
        assert execute("DELETE FROM messages WHERE id = ?", row["id"])["affected_rows"] == 1
        assert execute("SELECT COUNT(*) FROM messages WHERE session_id = ?", "sql-session")["rows"] == [{"count": 0}]

        client.post(base + "/admin/logout").raise_for_status()
        assert client.get(url).status_code == 401
        assert client.post(url, json=query).status_code == 401


def test_sql_diagnostic_checks_schema_parameters_and_rolls_back_bulk_writes(admin_pair):
    _, app, service, account, ordinary, prefix = admin_pair
    url = prefix + "/admin/v1/diagnostics/sql"
    service.store.save_session("sql-limit", ordinary["id"], "SQL fixture")
    with TestClient(app) as client:
        client.post(prefix + "/admin/login", json={"username": account["username"],
                                                  "password": "synthetic-password"}).raise_for_status()
        max_rows = client.get(url).json()["max_rows"]
        with service.store.connect() as db:
            db.executemany("INSERT INTO messages (session_id,role,content,created_at) VALUES (?,?,?,?)",
                           [("sql-limit", "user", "original", "2026-01-01T00:00:00+00:00")] * (max_rows + 1))

        for sql, params, expected in (
            ("SELECT password_hash FROM users", [], 403),
            ("SELECT * FROM auth_tokens", [], 403),
            ("DELETE FROM skill_file_approvals WHERE pack = ?", ["fixture"], 403),
            ("UPDATE service_tasks SET status = ? WHERE id = ?", ["failed", "fixture"], 403),
            ("UPDATE messages SET session_id = ? WHERE id = ?", ["wrong-session", 1], 403),
            ("UPDATE messages SET attachments = ? WHERE id = ?", ["not attachment data", 1], 403),
            ("UPDATE messages SET role = ? WHERE id = ?", ["unrecognized", 1], 400),
            ("DELETE FROM messages", [], 400),
            ("SELECT id FROM messages; SELECT id FROM messages", [], 400),
            ("SELECT id FROM messages WHERE id = ?", [], 400),
            ("INSERT INTO messages (session_id, role, content, created_at) VALUES (?, ?, ?, ?)",
             ["missing", "user", "missing parent", "2026-01-01T00:00:00+00:00"], 409),
            ("DELETE FROM messages WHERE session_id = ?", ["sql-limit"], 409),
        ):
            reply = client.post(url, json={"sql": sql, "params": params})
            assert reply.status_code == expected, reply.text
        rows = service.store.messages("sql-limit")
        assert len(rows) == max_rows + 1 and all(row["content"] == "original" for row in rows)
        limited = client.post(url, json={"sql": "SELECT * FROM messages WHERE session_id = ?", "params": ["sql-limit"]})
        assert limited.headers["cache-control"] == "no-store"
        assert len(limited.json()["rows"]) == max_rows and limited.json()["truncated"] is True


def test_downloaded_client_uploads_raw_file_with_prefix(admin_pair, tmp_path, monkeypatch):
    _, _, service, account, _, prefix = admin_pair
    service.admin_filebed = AdminFilebed(bucket="test-bed", prefix="operations", allow_upload=True)
    app = create_admin_app(service.settings, service, service.store)
    saved = {}

    class Storage:
        @staticmethod
        def put(key, source):
            saved[key] = source.read_bytes()

    monkeypatch.setattr(ObsObjects, "configured", staticmethod(lambda **kwargs: Storage()))
    package = tmp_path / "package.bin"
    package.write_bytes(b"\x00test payload\xff")
    key = "releases/fixture 01.bin"
    with running_admin(app, prefix) as base:
        with client_module.AdminClient(base, account["username"], "synthetic-password") as client:
            with pytest.raises(ValueError):
                client.request("PUT", "/admin/v1/runtime-config", upload=package)
            receipt = client.request("PUT", "/admin/v1/server-files/obs/" + key, upload=package)
            assert receipt["sha256"] == hashlib.sha256(package.read_bytes()).hexdigest()
            assert saved == {key: package.read_bytes()}


def test_downloaded_client_can_manage_models_users_agents_skills_and_permissions(admin_pair):
    _, app, service, account, _, prefix = admin_pair
    with running_admin(app, prefix) as base:
        with client_module.AdminClient(base, account["username"], "synthetic-password") as client:
            assert client.request("GET", "/admin/v1/openapi.json")["servers"] == [{"url": prefix or "/"}]
            provider = client.request("POST", "/admin/v1/providers", {"name": "API fixture", "base_url": "https://models.example.invalid/v1", "api_key": "synthetic-private-key"})
            model = client.request("POST", "/admin/v1/providers/" + provider["id"] + "/models", {"name": "general", "vision": False})
            assert client.request("PUT", "/admin/v1/models/" + model["id"], {"max_concurrent_requests": 2}) is None
            listing = client.request("GET", "/admin/v1/providers")
            assert listing["providers"][0]["models"][0]["max_concurrent_requests"] == 2
            assert client_module.redact(listing)["providers"][0]["api_key"] == "********"
            user = client.request("POST", "/admin/v1/users", {"username": "api-colleague", "password": "synthetic-user-password"})
            client.request("PUT", f"/admin/v1/users/{user['id']}/model-access", {"allowed_provider_ids": [provider["id"]], "allowed_model_ids": [model["id"]]})
            client.request("PUT", f"/admin/v1/users/{user['id']}/tool-access", {"allowed_tool_names": ["list_dir"]})
            assert client.request("GET", f"/admin/v1/users/{user['id']}/tool-access")["allowed_tool_names"] == ["list_dir"]
            agent = client.request("POST", "/admin/v1/agents", {"slug": "api-reviewer", "name": "API Reviewer", "description": "Synthetic agent", "default_model_id": model["id"]})
            assert client.request("GET", f"/admin/v1/agents/{agent['id']}/mcp")["endpoint"]
            text = "---\nname: api-fixture\ndescription: Synthetic instructions\n---\nOnly inspect supplied test files."
            client.request("PUT", "/admin/v1/skill-source/api-fixture.md", {"content": text})
            client.request("POST", "/admin/v1/default-skills/import/api-fixture.md")
            client.request("PUT", "/admin/v1/skill-scripts/api-fixture/scripts/run.py", {"content": "print('fixture')\n"})
            gate = client.request("GET", "/admin/v1/skill-security/api-fixture/scripts/run.py")
            assert not gate["trusted"]
            approved = client.request("POST", "/admin/v1/skill-security/api-fixture/scripts/run.py", {"sha256": gate["current"]["sha256"]})
            assert approved["trusted"]
            revoked = client.request("DELETE", "/admin/v1/skill-security/api-fixture/scripts/run.py", {"sha256": approved["approved"]["sha256"]})
            assert revoked["status"] == "revoked"
            assert client.request("GET", "/admin/v1/tasks") == []
            client.request("DELETE", "/admin/v1/agents/" + agent["id"])
            client.request("DELETE", "/admin/v1/users/" + user["id"])
            session_cookie = next(iter(client.cookies)).value
        assert service.store.user_for_token(session_cookie) is None


def test_retire_atomic_qc_preserves_custom_agents_and_skills(admin_pair):
    _, app, service, account, _, prefix = admin_pair
    registry = service.agent_registry
    original = registry.list()
    assert not any(item["slug"].startswith("qc-") for item in original)
    assert not any(item["name"].startswith("qc-") for item in service.store.default_skills())
    name = "qc-flowchart-steps"
    entry = name + ".md"
    text = f"---\nname: {name}\ndescription: Fixture\n---\nFixture instructions"
    service.store.upsert_default_skill(entry, text)
    stock = registry.save({
        "slug": name, "name": "流程图与操作步骤检查", "version": "1.0.0",
        "description": "只检查流程图结构是否可执行，以及流程、判断和分支是否与操作步骤一致。",
        "system_prompt": (
            "只执行 qc-flowchart-steps 的原子任务。先调用 use_skill 加载该技能并遵循其输入、判定和输出要求。"
            "直接处理所给资料，无须委派子智能体、写工作文档或生成 HTML 报告。通过 submit_results 直接交付检查结论，files=[]。"
        ),
        "skill_names": [entry], "group_name": "test_group", "disclosed_model_ids": [],
    })
    custom = registry.save({**stock, "slug": "qc-ui-details", "system_prompt": "Custom"})
    with running_admin(app, prefix) as base:
        env = {**os.environ, "UMEKO_ADMIN_URL": base, "UMEKO_ADMIN_USERNAME": account["username"],
               "UMEKO_ADMIN_PASSWORD": "synthetic-password", "UMEKO_ADMIN_PROXY": "", "UMEKO_ADMIN_CA_FILE": ""}
        command = [sys.executable, "-m", "scripts.retire_atomic_qc"]
        root = Path(__file__).resolve().parents[1]
        subprocess.run(command, cwd=root, env=env, check=True, timeout=30)
        assert registry.by_slug(name) == stock
        subprocess.run([*command, "--apply"], cwd=root, env=env, check=True, timeout=30)
        with pytest.raises(KeyError):
            registry.by_slug(name)
        retired = registry.get(stock["id"])
        assert retired == {**stock, "enabled": False, "updated_at": retired["updated_at"]}
        subprocess.run([*command, "--apply"], cwd=root, env=env, check=True, timeout=30)
        assert registry.get(stock["id"]) == retired
    assert registry.get(custom["id"]) == custom
    assert service.store.default_skill(entry) == text
    assert [registry.get(item["id"]) for item in original] == original


def test_cli_output_redaction_and_preflight_before_mutation(admin_pair, tmp_path):
    _, app, _, account, _, prefix = admin_pair
    with running_admin(app, prefix) as base:
        script = tmp_path / "downloaded_admin_api.py"
        with httpx.Client(trust_env=False) as downloader:
            response = downloader.get(base + "/admin/automation/skill/scripts/admin_api.py")
            assert response.status_code == 200
            script.write_bytes(response.content)
        env = {**os.environ, "UMEKO_ADMIN_URL": base, "UMEKO_ADMIN_USERNAME": account["username"], "UMEKO_ADMIN_PASSWORD": "synthetic-password"}
        body = tmp_path / "request.json"
        body.write_text(json.dumps({"name": "cli-fixture"}), encoding="utf-8")
        private = tmp_path / "one-time.json"
        command = [sys.executable, str(script), "POST", "/admin/v1/service-accounts", "--json-file", str(body), "--secrets-output", str(private)]
        result = subprocess.run(command, env=env, capture_output=True, text=True, encoding="utf-8")
        assert result.returncode == 0, result.stderr
        secret = json.loads(private.read_text(encoding="utf-8"))["token"]
        assert secret not in result.stdout and secret not in result.stderr
        assert json.loads(result.stdout)["token"] == "********"
        again = subprocess.run(command, env=env, capture_output=True, text=True, encoding="utf-8")
        assert again.returncode == 2  # Existing private destination fails before POST.
        with client_module.AdminClient(base, account["username"], "synthetic-password") as client:
            assert len(client.request("GET", "/admin/v1/service-accounts")["accounts"]) == 1
        # Redaction preserves OpenAPI field definitions, which are dictionaries.
        spec = {"properties": {"password": {"type": "string"}, "api_key": {"type": "string"}}}
        assert client_module.redact(spec) == spec
