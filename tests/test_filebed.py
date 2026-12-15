"""The embedded host can reuse storage while keeping workspaces and approvals separate."""

import hashlib
import io
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import Mock

from fastapi.testclient import TestClient
import pytest

from umeko.config import ModelConfig, Settings
from umeko.host.browser_runtime import resolve_browser
from umeko.host.filebed import AdminFilebed, FilebedConfigurationError
from umeko.host.obs_checkpoints import ObsObjects
from umeko.server import admin_files
from umeko.server.admin import create_admin_app
from umeko.server.app import create_app

_BYTES = {"Content-Type": "application/octet-stream"}
_UPLOAD = "/admin/v1/server-files/obs/"
_ACCOUNT = {"username": "test_owner", "password": "test-only-password"}


@pytest.fixture
def storage(monkeypatch):
    calls = []
    data = {}

    def connect(**options):
        client = Mock()
        calls.append((options, client))

        def put(bucket, key, source):
            data[bucket, key] = Path(source).read_bytes()
            return SimpleNamespace(status=200)

        def get(bucket, key, **kwargs):
            stream = io.BytesIO(data[bucket, key])
            return SimpleNamespace(status=200, body=SimpleNamespace(response=stream))

        client.putFile.side_effect = put
        client.getObject.side_effect = get
        return client

    monkeypatch.setitem(sys.modules, "obs", SimpleNamespace(ObsClient=connect))
    monkeypatch.delenv("UMEKO_EXPERIMENTAL_OBS_REPLICAS", raising=False)
    monkeypatch.delenv("SEVENZIP_PATH", raising=False)
    return calls, data


@pytest.fixture(params=["", "/operations/console"])
def embedded(request, tmp_path, storage, monkeypatch, test_database_url):
    prefix = request.param
    credentials = Mock(return_value=("fixture-id", "fixture-secret", "fixture-token"))
    bed = AdminFilebed(endpoint="objects.example.invalid", bucket="test-shared", prefix="service/artifacts",
                       credentials=credentials, allow_upload=True, ca_file="test-ca.pem")
    monkeypatch.setenv("UMEKO_ADMIN_FILES_OBS_BUCKET", "different")
    monkeypatch.setenv("UMEKO_ADMIN_FILES_OBS_PREFIX", "other")
    monkeypatch.setenv("UMEKO_SEVENZIP_DIR", str(tmp_path / "managed"))
    settings = Settings(ModelConfig("test", "", "https://models.example.invalid"), admin_base_path=prefix,
                        database_url=test_database_url)
    app = create_app(settings, data_root=tmp_path / "data", workspace_root=tmp_path / "work", admin_filebed=bed)
    service = app.state.agent_service
    store = service.store
    store.create_user(**_ACCOUNT, role="admin")
    admin = create_admin_app(settings, service, store)
    try:
        with TestClient(admin) as client:
            yield client, prefix, service, credentials, app
    finally:
        service.run_manager.shutdown()


def test_host_upload_rotation_and_publisher_approval(embedded, storage, monkeypatch):
    client, prefix, service, credentials, _ = embedded
    calls, data = storage
    files = prefix + "/admin/v1/server-files"
    browser = prefix + "/admin/v1/browser"
    key = "releases/v2/program"
    payload = b"test bytes"
    digest = hashlib.sha256(payload).hexdigest()
    client.post(prefix + "/admin/login", json=_ACCOUNT).raise_for_status()
    listing = client.get(files).raise_for_status().json()
    assert listing["obs_import"] and listing["obs_upload"] and listing["sevenzip_install"]
    assert client.get(browser).json()["filebed_configured"]
    assert service.checkpoints is None and service.session_workspace_storage is None
    credentials.assert_not_called()
    receipt = client.put(files + "/obs/" + key, content=payload, headers=_BYTES).raise_for_status().json()
    assert receipt == {"key": key, "size": len(payload), "sha256": digest}
    assert data == {("test-shared", "service/artifacts/" + key): payload}
    assert calls[0][0]["server"] == "https://objects.example.invalid"
    assert calls[0][0]["security_token"] == "fixture-token" and calls[0][0]["ssl_verify"] == "test-ca.pem"
    credentials.return_value = ("rotated", "rotated-secret")
    action = {"instance": listing["instance"], "path": "program"}
    client.post(files + "/import-obs", json={**action, "key": key}).raise_for_status()
    assert calls[-1][0]["access_key_id"] == "rotated" and calls[-1][0]["security_token"] is None
    installed = Mock()
    monkeypatch.setattr(admin_files, "install_seven_zip", installed)
    assert client.post(files + "/sevenzip", json=action).status_code == 502
    installed.assert_not_called()
    data["test-shared", "service/artifacts/approved-7zip.json"] = json.dumps({"binaries": [digest]}).encode()
    client.post(files + "/sevenzip", json=action).raise_for_status()
    installed.assert_called_once()
    candidate = {"enabled": True, "obs_key": key}
    assert client.put(browser, json=candidate).status_code == 400
    data["test-shared", "service/artifacts/browser-approved.json"] = json.dumps({key: digest}).encode()
    client.put(browser, json=candidate).raise_for_status()
    owner = service.store.create_user("fixture_user", "test-only")
    effective = service.effective_settings_for(owner["id"])
    path = resolve_browser(effective, service.data_root, filebed=service.admin_filebed)
    assert Path(path).read_bytes() == payload
    assert "rotated-secret" not in repr(service.store.config()) and "rotated-secret" not in os.environ.values()
    assert all(connection.close.call_count == 1 for _, connection in calls)


def test_upload_is_bounded_and_admin_only(embedded, storage, monkeypatch):
    client, prefix, service, credentials, app = embedded
    _, data = storage
    url = prefix + _UPLOAD

    def upload(key, body=b"raw"):
        return client.put(url + key, content=body, headers=_BYTES)

    with TestClient(app) as public:
        assert public.put(_UPLOAD + "item", content=b"raw", headers=_BYTES).status_code == 404
    assert upload("item").status_code == 401
    user = service.store.create_user("test_reader", "test-only")
    client.cookies.set("umeko_admin", service.store.issue_token(user["id"]), path=prefix or "/")
    assert upload("item").status_code == 401
    client.cookies.clear()
    client.post(prefix + "/admin/login", json=_ACCOUNT).raise_for_status()
    assert client.put(url + "item", json={}).status_code == 415
    for name in ("browser-approved.json", "approved-7zip.json", "approved%2D7zip.json"):
        assert upload(name).status_code == 403
    for name in ("%2e%2e/other", "%2Fabsolute", "nested//item", "a%5Cb", "%252e%252e/other"):
        assert upload(name).status_code == 400
    assert upload("blank", b"").status_code == 400
    monkeypatch.setattr(admin_files, "_MAX_UPLOAD", 3)
    assert upload("large", b"four").status_code == 413
    assert upload("chunked", iter([b"12", b"34"])).status_code == 413
    credentials.assert_not_called()
    credentials.side_effect = RuntimeError("hidden-value")
    response = upload("file")
    assert response.status_code == 503 and "hidden-value" not in response.text
    assert not data
    client.post(prefix + "/admin/logout").raise_for_status()
    assert upload("item").status_code == 401


def test_shared_bucket_requires_separate_prefix_and_explicit_write(monkeypatch, storage):
    calls, _ = storage
    for key in ("ADMIN_FILES_OBS_PREFIX", "ADMIN_FILES_OBS_BUCKET", "ADMIN_FILES_OBS_UPLOAD"):
        monkeypatch.delenv("UMEKO_" + key, raising=False)
    monkeypatch.setenv("UMEKO_OBS_BUCKET", "shared")
    monkeypatch.setenv("UMEKO_OBS_PREFIX", "workspaces")
    monkeypatch.setenv("UMEKO_OBS_ENDPOINT", "storage.example.invalid")
    monkeypatch.setenv("UMEKO_OBS_ACCESS_KEY_ID", "synthetic")
    monkeypatch.setenv("UMEKO_OBS_SECRET_ACCESS_KEY", "synthetic-secret")
    assert ObsObjects.from_environment(Settings(ModelConfig("test", "", "https://models.example.invalid"))) is None
    assert not AdminFilebed.from_environment().configured
    monkeypatch.setenv("UMEKO_ADMIN_FILES_OBS_PREFIX", "service/artifacts/")
    bed = AdminFilebed.from_environment()
    assert bed.configured and not bed.allow_upload
    for prefix in ("service", "service/artifacts", "service/artifacts/sub"):
        assert not bed.separate_from(SimpleNamespace(bucket="shared", prefix=prefix)).configured
    assert bed.separate_from(SimpleNamespace(bucket="shared", prefix="service/artifacts-v2")).configured
    assert bed.separate_from(SimpleNamespace(bucket="other", prefix="service")).configured
    with bed.open() as objects:
        assert (objects.bucket, objects.prefix) == ("shared", "service/artifacts")
    assert calls[-1][0]["server"] == "https://storage.example.invalid"
    monkeypatch.setenv("UMEKO_ADMIN_FILES_OBS_BUCKET", "dedicated")
    assert AdminFilebed.from_environment().bucket == "dedicated"
    monkeypatch.setenv("UMEKO_ADMIN_FILES_OBS_PREFIX", "../workspaces")
    with pytest.raises(FilebedConfigurationError), AdminFilebed.from_environment().open():
        pytest.fail("Invalid namespace was accepted")
