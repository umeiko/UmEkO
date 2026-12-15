"""Exercise the administrator filesystem and trusted artifact activation with isolated data."""

import hashlib
import io
import json
import os
from pathlib import Path
import time
from types import SimpleNamespace
import zipfile

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from umeko import archives
from umeko.agent import UmekoAgent
from umeko.config import ModelConfig, Settings
from umeko.host.browser_runtime import resolve_browser
from umeko.host.obs_checkpoints import CheckpointError
from umeko.server import admin_files
from umeko.server.admin import create_admin_app
from umeko.server.app import create_app
from umeko.skills.browser import BrowserSession


@pytest.fixture(params=["", "/operations/console"])
def files_admin(tmp_path, monkeypatch, request, test_database_url):
    prefix = request.param
    monkeypatch.setenv("UMEKO_ADMIN_FILES_OBS_BUCKET", "test-artifacts")
    monkeypatch.setenv("UMEKO_ADMIN_FILES_OBS_PREFIX", "software")
    monkeypatch.setenv("UMEKO_ADMIN_SEVENZIP_APPROVAL_KEY", "approved.json")
    monkeypatch.setenv("UMEKO_ADMIN_BROWSER_APPROVAL_KEY", "browser-approved.json")
    monkeypatch.setenv("UMEKO_SEVENZIP_DIR", str(tmp_path / "runtime"))
    monkeypatch.delenv("SEVENZIP_PATH", raising=False)
    settings = Settings(ModelConfig("fixture", "synthetic-key", "https://models.example.invalid"),
                        base_path="/example/workbench", admin_base_path=prefix, database_url=test_database_url)
    user = create_app(settings, data_root=tmp_path / "data", workspace_root=tmp_path / "output")
    service = user.state.agent_service
    store = service.store
    store.create_user("test_admin", "fixture-password", role="admin")
    ordinary = store.create_user("test_owner", "fixture-password")
    admin = create_admin_app(settings, service, store)
    try:
        yield TestClient(admin), user, service, ordinary, prefix
    finally:
        service.run_manager.shutdown()


@pytest.fixture
def object_store(monkeypatch):
    payloads = {"releases/native.bin": b"fixture binary", "releases/unapproved.bin": b"fixture alternative"}
    modified = "2026-01-02T03:04:05.000Z"

    class FixtureObjects:
        prefix = "software"

        def list_folder(self, folder, marker, limit):
            prefix = folder + "/" if folder else ""
            leaves = {}
            for key, body in payloads.items():
                if key.startswith(prefix):
                    segment, nested, _ = key.removeprefix(prefix).partition("/")
                    path = prefix + segment + nested
                    leaves[path] = None if nested else body
            keys = sorted(key for key in leaves if marker is None or key > marker)
            page = keys[:limit]
            return SimpleNamespace(
                contents=[SimpleNamespace(key=f"{self.prefix}/{key}", size=len(leaves[key]), lastModified=modified)
                          for key in page if leaves[key] is not None],
                commonPrefixs=[SimpleNamespace(prefix=f"{self.prefix}/{key}") for key in page if leaves[key] is None],
                is_truncated=len(keys) > len(page), next_marker=None,
            )

        @staticmethod
        def metadata(key):
            if key not in payloads:
                raise CheckpointError("missing object")
            return SimpleNamespace(contentLength=len(payloads[key]), lastModified=modified)

        @staticmethod
        def read_prefix(key, limit):
            return payloads[key][:limit]

        @staticmethod
        def read(key, target, limit):
            if key not in payloads:
                target.write(b"partially downloaded")
                raise CheckpointError("fixture download failure")
            if len(payloads[key]) > limit:
                raise CheckpointError("fixture object exceeds limit")
            target.write(payloads[key])

    def configured(*, bucket, prefix, **options):
        assert (bucket, prefix) == ("test-artifacts", "software")
        return FixtureObjects()

    monkeypatch.setattr(admin_files.ObsObjects, "configured", staticmethod(configured))
    return payloads


def test_filebed_browse_and_preview_are_read_only(files_admin, object_store):
    client, _, service, _, prefix = files_admin
    url = prefix + "/admin/v1/server-files"
    object_store.update({
        "releases/page.html": b"<b>source only</b>\n",
        "releases/long.log": b"a" * (64 * 1024 - 1) + "汉字".encode(),
        "releases/fake.png": b"not an image",
        "releases/large.png": b"0" * (8 * 1024 * 1024 + 1),
        "approved.json": b"{\"binaries\":[]}",
        "releases/empty.txt": b"",
    })
    with io.BytesIO() as image:
        Image.new("RGB", (8, 8), (101, 163, 94)).save(image, format="PNG")
        object_store["releases/sample.png"] = image.getvalue()
    object_store.update({f"many/{i:03}.txt": b"x" for i in range(101)})
    with client:
        assert client.get(url + "/obs").status_code == 401
        assert client.get(url + "/obs/preview", params={"key": "releases/page.html"}).status_code == 401
        _login(client, prefix)
        folders = client.get(url + "/obs").raise_for_status().json()
        assert [item["key"] for item in folders["entries"]] == ["many", "releases"]
        assert client.get(url + "/obs", params={"folder": "../elsewhere"}).status_code == 400
        page = client.get(url + "/obs", params={"folder": "many"}).raise_for_status().json()
        assert len(page["entries"]) == 100
        params = {"folder": "many", "cursor": page["next_cursor"]}
        next_page = client.get(url + "/obs", params=params).raise_for_status().json()
        assert [item["key"] for item in next_page["entries"]] == ["many/100.txt"]
        assert next_page["next_cursor"] is None
        assert client.get(url + "/obs", params={**params, "folder": "releases"}).status_code == 400

        def preview(name):
            response = client.get(url + "/obs/preview", params={"key": "releases/" + name}).raise_for_status()
            assert response.headers["cache-control"] == "no-store"
            return response.json()

        text = preview("page.html")
        assert text["kind"] == "text" and text["content"] == "<b>source only</b>\n"
        assert preview("empty.txt")["content"] == ""
        long_text = preview("long.log")
        assert long_text["truncated"] and long_text["content"] == "a" * (64 * 1024 - 1)
        raster = preview("sample.png")
        assert raster["kind"] == "image" and raster["content"].startswith("data:image/png;base64,")
        assert preview("large.png")["reason"] == "too_large"
        assert preview("fake.png")["reason"] == "invalid_content"
        assert preview("native.bin")["reason"] == "unsupported"
        assert client.get(url + "/obs/preview", params={"key": "approved.json"}).status_code == 403
        assert not (service.data_root / "ops-files").exists()


def _login(client, prefix):
    result = client.post(prefix + "/admin/login", json={"username": "test_admin", "password": "fixture-password"})
    result.raise_for_status()


def _browser_turn(service, session_id):
    run = service.create_run(session_id, "browser fixture", [])
    for _ in range(500):
        if run.finished:
            break
        time.sleep(.01)
    assert run.status == "completed"
    return run.reply


def _probe_browser(client, url, payload):
    # TestClient waits for FastAPI background work after receiving the HTTP response.
    response = client.post(url + "/probe", json=payload)
    assert response.status_code == 202 and response.json()["status"] == "running"
    result = client.get(url + "/probe/" + response.json()["id"]).raise_for_status().json()
    assert result["instance"] == response.json()["instance"]
    return result


def test_browser_controls_are_admin_only_and_change_existing_sessions(files_admin, tmp_path, monkeypatch):
    client, _, service, owner, prefix = files_admin
    url = prefix + "/admin/v1/browser"
    release = tmp_path / "browsers"
    monkeypatch.setenv("UMEKO_BROWSER_DIR", str(release))
    name = "chrome.exe" if os.name == "nt" else "chrome"
    candidate = {"enabled": True, "executable_path": str(release / name)}

    def report(agent, prompt, images=None):
        if "playwright_browser" not in agent._skills:
            return "disabled"
        return agent.settings.browser_executable_path or "auto"

    monkeypatch.setattr(UmekoAgent, "chat", report)
    with client:
        assert client.get(url).status_code == 401
        assert client.put(url, json=candidate).status_code == 401
        assert client.post(url + "/probe", json=candidate).status_code == 401
        _login(client, prefix)
        session = service.create_session(user_id=owner["id"])
        assert _browser_turn(service, session.id) == "disabled"
        for invalid in ("../" + name, str(tmp_path / name), str(release / "python"), str(service.data_root / name)):
            assert client.put(url, json={"enabled": True, "executable_path": invalid}).status_code == 400
        assert client.put(url, json={**candidate, "sandbox": False}).status_code == 422
        assert client.put(url, json={**candidate, "args": []}).status_code == 422
        assert client.put(url, content=json.dumps(candidate), headers={"Content-Type": "text/plain"}).status_code == 415
        # The browser has not been installed yet. Startup, GET, PUT, and unrelated turns must still work.
        client.put(url, json=candidate).raise_for_status()
        assert client.get(url).json()["executable_path"] == candidate["executable_path"]
        assert _browser_turn(service, session.id) == candidate["executable_path"]
        assert _probe_browser(client, url, candidate)["status"] == "failed"
        assert client.get(url).json()["enabled"]
        client.put(url, json={"enabled": True}).raise_for_status()
        assert _browser_turn(service, session.id) == "auto"
        service.store.set_tool_dispatch("playwright_browser", False)
        assert _browser_turn(service, session.id) == "disabled"
        service.store.set_tool_dispatch("playwright_browser", True)
        client.put(url, json={"enabled": False}).raise_for_status()
        assert _browser_turn(service, session.id) == "disabled"
        client.post(prefix + "/admin/logout").raise_for_status()
        assert client.get(url).status_code == 401
        service.evict_all_sessions()


def test_browser_filebed_checks_approval_and_pins_each_replica(files_admin, object_store, tmp_path, monkeypatch):
    client, _, service, owner, prefix = files_admin
    url = prefix + "/admin/v1/browser"
    key = "releases/native.bin"
    approved = "browser-approved.json"
    raw = object_store[key]
    digest = hashlib.sha256(raw).hexdigest()
    payload = {"enabled": True, "obs_key": key}
    # Never launch a fixture executable.
    monkeypatch.setattr(BrowserSession, "probe", lambda session: "test-version")
    with client:
        _login(client, prefix)
        assert client.put(url, json={**payload, "sha256": digest}).status_code == 422
        assert client.put(url, json={**payload, "obs_key": "../kernel.zip"}).status_code == 400
        assert client.put(url, json=payload).status_code == 400
        object_store[approved] = json.dumps({key: digest}).encode()
        preview = prefix + "/admin/v1/server-files/obs/preview"
        assert client.get(preview, params={"key": approved}).status_code == 403
        object_store[key] = b"replaced"
        assert "SHA-256" in _probe_browser(client, url, payload)["error"]
        assert not client.get(url).json()["enabled"]
        object_store[key] = raw
        probe = _probe_browser(client, url, payload)
        assert probe["status"] == "succeeded"
        assert probe["version"] == "test-version" and probe["sha256"] == digest
        assert not client.get(url).json()["enabled"]
        assert client.put(url, json={**payload, "expected_sha256": "0" * 64}).status_code == 409
        saved = client.put(url, json={**payload, "expected_sha256": digest}).raise_for_status().json()
        assert saved["sha256"] == digest
        effective = service.effective_settings_for(owner["id"])
        replica = tmp_path / "fresh"
        assert not replica.exists()
        object_store[key] = b"new version"
        assert resolve_browser(effective, service.data_root) == probe["executable_path"]
        with pytest.raises(ValueError, match="SHA-256"):
            resolve_browser(effective, replica)
        object_store[key] = raw
        binary = Path(resolve_browser(effective, replica))
        assert binary.is_relative_to(replica) and binary.read_bytes() == raw and os.access(binary, os.X_OK)
        del object_store[approved]
        client.put(url, json={**payload, "enabled": False}).raise_for_status()
        assert not client.get(url).json()["enabled"]
        probe_url = url + "/probe/" + probe["id"]
        with service.store.connect() as db:
            db.execute("UPDATE browser_probes SET expires_at=? WHERE id=?", ("2000-01-01", probe["id"]))
        assert client.get(probe_url).status_code == 404
        client.post(prefix + "/admin/logout").raise_for_status()
        assert client.get(probe_url).status_code == 401


def test_another_host_reads_browser_configuration_and_probe(files_admin, object_store, tmp_path, monkeypatch):
    client, _, service, owner, prefix = files_admin
    url = prefix + "/admin/v1/browser"
    key = "releases/native.bin"
    sha = hashlib.sha256(object_store[key]).hexdigest()
    object_store["browser-approved.json"] = json.dumps({key: sha}).encode()
    monkeypatch.setattr(BrowserSession, "probe", lambda session: "fixture-version")
    data = tmp_path / "second-host" if service.settings.database_url else service.data_root
    second = create_app(service.settings, data_root=data, workspace_root=tmp_path / "second-work")
    host = second.state.agent_service
    try:
        with client, TestClient(create_admin_app(host.settings, host, host.store)) as other:
            _login(client, prefix)
            _login(other, prefix)
            payload = {"enabled": True, "obs_key": key}
            saved = client.put(url, json=payload).raise_for_status().json()
            probe = _probe_browser(client, url, payload)
            view = other.get(url).raise_for_status().json()
            assert view["instance"] != saved["instance"] and view["sha256"] == saved["sha256"]
            assert other.get(url + "/probe/" + probe["id"]).json() == probe
            if data != service.data_root:
                assert not (data / "browser-runtime").exists()
            binary = Path(resolve_browser(host.effective_settings_for(owner["id"]), host.data_root))
            assert binary.is_relative_to(data) and binary.read_bytes() == object_store[key]
    finally:
        host.run_manager.shutdown()


def test_browser_archive_keeps_companion_files_and_checks_entry(files_admin, object_store):
    client, _, service, owner, prefix = files_admin
    key = "releases/shell.zip"
    name = "chrome-headless-shell.exe" if os.name == "nt" else "chrome-headless-shell"
    content = io.BytesIO()
    with zipfile.ZipFile(content, "w") as bundle:
        bundle.writestr("container/bin/" + name, b"fixture")
        bundle.writestr("container/bin/icudtl.dat", b"required data")
    object_store[key] = content.getvalue()
    digest = hashlib.sha256(object_store[key]).hexdigest()
    object_store["browser-approved.json"] = json.dumps({key: digest}).encode()
    url = prefix + "/admin/v1/browser"
    with client:
        _login(client, prefix)
        payload = {"enabled": True, "obs_key": key}
        for path in ("/outside/" + name, "../" + name, "bin/python"):
            assert client.put(url, json={**payload, "executable_path": path}).status_code == 400
        client.put(url, json=payload).raise_for_status()
        assert not (service.data_root / "browser-runtime").exists()
        try:
            archives.seven_zip_binary()
        except ValueError:
            pytest.skip("Native 7-Zip is not installed")
        binary = Path(resolve_browser(service.effective_settings_for(owner["id"]), service.data_root))
        assert binary.read_bytes() == b"fixture"
        assert binary.with_name("icudtl.dat").read_bytes() == b"required data"
        client.put(url, json={**payload, "executable_path": "bin/" + name}).raise_for_status()
        assert resolve_browser(service.effective_settings_for(owner["id"]), service.data_root) == str(binary)


def test_admin_server_files_read_import_and_mutate(files_admin, object_store):
    client, app, service, ordinary, prefix = files_admin
    url = prefix + "/admin/v1/server-files"
    root = service.data_root / "ops-files"
    with TestClient(app) as user_client:
        assert user_client.get("/example/workbench/admin/v1/server-files").status_code == 404
    with client:
        assert client.get(url).status_code == 401
        token = service.store.issue_token(ordinary["id"])
        client.cookies.set("umeko_admin", token, path=prefix or "/")
        assert client.get(url).status_code == 401
        assert not root.exists()
        client.cookies.clear()
        _login(client, prefix)
        listing = client.get(url).raise_for_status().json()
        assert listing["obs_import"] and listing["sevenzip_install"] and listing["entries"] == []
        assert listing["cwd"] == "" and listing["directory"] == str(root)
        instance = {"instance": listing["instance"]}
        operation = url + "/operation"
        create = {**instance, "operation": "mkdir", "path": "release"}
        assert client.post(operation, json={**create, "instance": "1" * 32}).status_code == 409
        assert not (root / "release").exists()
        assert client.post(operation, content=json.dumps(create)).status_code == 415
        assert client.post(operation, json=create).status_code == 204

        import_url = url + "/import-obs"
        upload = {**instance, "key": "releases/native.bin", "path": "release/native.bin"}
        assert client.post(import_url, json={**upload, "key": "../outside"}).status_code == 400
        assert client.post(import_url, json={**upload, "key": "unavailable"}).status_code == 502
        assert list((root / "release").iterdir()) == []
        assert client.post(import_url, json=upload).status_code == 204
        assert client.post(import_url, json=upload).status_code == 409
        ls = client.get(url, params={**instance, "path": "release"}).raise_for_status().json()
        assert ls["cwd"] == "release" and [entry["name"] for entry in ls["entries"]] == ["native.bin"]

        copy = {**instance, "operation": "cp", "path": "release", "destination": "backup"}
        assert client.post(operation, json=copy).status_code == 204
        assert client.post(operation, json={**copy, "destination": "../elsewhere"}).status_code == 400
        move = {**instance, "operation": "mv", "path": "backup/native.bin", "destination": "staged.bin"}
        assert client.post(operation, json=move).status_code == 204
        assert not (root / "backup" / "native.bin").exists()
        assert client.post(operation, json={**move, "path": "release/native.bin"}).status_code == 409
        args = {**instance, "path": "staged.bin"}
        response = client.get(url + "/download", params=args).raise_for_status()
        assert response.content == object_store[upload["key"]]
        assert response.headers["content-disposition"].startswith("attachment;")
        assert response.headers["x-content-type-options"] == "nosniff"
        hidden = root / "linked.bin"
        os.link(root / "staged.bin", hidden)
        assert client.get(url + "/download", params={**args, "path": hidden.name}).status_code == 400
        client.post(prefix + "/admin/logout").raise_for_status()
        assert client.get(url + "/download", params=args).status_code == 401
        assert client.post(operation, json=create).status_code == 401


def test_web_activation_uses_publisher_manifest(files_admin, object_store, monkeypatch):
    client, _, service, _, prefix = files_admin
    url = prefix + "/admin/v1/server-files"
    key = "releases/native.bin"
    digest = hashlib.sha256(object_store[key]).hexdigest()
    invoked = []
    monkeypatch.setattr(admin_files, "install_seven_zip", lambda path, sha, **options: invoked.append((path, sha)))
    with client:
        _login(client, prefix)
        instance = client.get(url).raise_for_status().json()["instance"]
        assert not client.get(url).json()["obs_upload"]
        response = client.put(url + "/obs/item", content=b"test", headers={"Content-Type": "application/octet-stream"})
        assert response.status_code == 403
        path = "native.bin"
        imported = {"instance": instance, "path": path, "key": key}
        client.post(url + "/import-obs", json=imported).raise_for_status()
        activation = {"instance": instance, "path": path}
        object_store["approved.json"] = json.dumps({"binaries": ["0" * 64]}).encode()
        assert client.post(url + "/sevenzip", json=activation).status_code == 403
        assert invoked == []
        object_store["approved.json"] = json.dumps({"binaries": [digest], "dlls": []}).encode()
        result = client.post(url + "/sevenzip", json=activation).raise_for_status()
        assert result.json() == {"sha256": digest}
        assert invoked == [(service.data_root / "ops-files" / path, digest)]
        assert client.post(url + "/import-obs", json={**imported, "key": "approved.json"}).status_code == 403


def test_web_activation_enables_archive_tools_without_restart(files_admin, object_store, monkeypatch):
    admin, app, _, _, prefix = files_admin
    try:
        native = Path(archives.seven_zip_binary()).resolve()
    except ValueError:
        pytest.skip("Native 7-Zip is not installed")
    object_store["native.bin"] = native.read_bytes()
    manifest = {"binaries": [hashlib.sha256(object_store["native.bin"]).hexdigest()]}
    dll = native.with_name("7z.dll")
    dll_path = None
    if os.name == "nt" and dll.is_file():
        dll_path = dll.name
        object_store[dll_path] = dll.read_bytes()
        manifest["dlls"] = [hashlib.sha256(object_store[dll_path]).hexdigest()]
    object_store["approved.json"] = json.dumps(manifest).encode()
    monkeypatch.setattr(archives, "_system_seven_zip", lambda: None)
    url = prefix + "/admin/v1/server-files"
    with admin, TestClient(app) as user:
        workbench = "/example/workbench"
        login = {"username": "test_owner", "password": "fixture-password"}
        user.post(workbench + "/v1/auth/login", json=login).raise_for_status()
        session = user.post(workbench + "/v1/sessions", json={}).raise_for_status().json()["id"]
        base = f"{workbench}/v1/sessions/{session}"
        bundle = io.BytesIO()
        with zipfile.ZipFile(bundle, "w") as archive:
            archive.writestr("verify.txt", "management plane hot install")
        user.post(base + "/files?filename=bundle.zip", content=bundle.getvalue()).raise_for_status()
        extract = base + "/workspace/extract"
        input_file = {"path": "attachments/bundle.zip"}
        assert user.post(extract, json=input_file).status_code == 400
        _login(admin, prefix)
        origin = {"instance": admin.get(url).raise_for_status().json()["instance"]}
        for key in filter(None, ("native.bin", dll_path)):
            admin.post(url + "/import-obs", json={**origin, "key": key, "path": key}).raise_for_status()
        admin.post(url + "/sevenzip", json={**origin, "path": "native.bin", "dll": dll_path}).raise_for_status()
        assert admin.get(url).raise_for_status().json()["sevenzip_active"]
        result = user.post(extract, json=input_file).raise_for_status().json()
        status = user.get(f"{base}/workspace/files/raw/{result['path']}/verify.txt").raise_for_status()
        assert status.text == "management plane hot install"
