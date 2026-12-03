"""Administrator controls and scheduler behavior with synthetic tasks."""

from dataclasses import replace
import time

from fastapi.testclient import TestClient
import pytest

from conftest import wait_task
from umeko.server.admin import create_admin_app


def bearer(account):
    return {"Authorization": "Bearer " + account["token"]}


def admin_client(app, prefix):
    service, store = app.state.agent_service, app.state.store
    store.create_user("test_owner", "test-password", "admin")
    return TestClient(create_admin_app(replace(service.settings, admin_base_path=prefix), service, store))


def login(admin, prefix):
    admin.post(prefix + "/admin/login", json={"username": "test_owner", "password": "test-password"}).raise_for_status()


def test_account_limits_schedule_other_callers_and_update_live(machine_app):
    app, a, b, settings = machine_app
    tasks = app.state.task_service
    tasks.settings = replace(settings, task_workers=2)
    service = app.state.agent_service
    service.agent_registry.save({"slug": "second", "name": "Second", "description": "Synthetic agent"})
    prefix = "/management/ops"
    with admin_client(app, prefix) as admin, TestClient(app, base_url="http://127.0.0.1") as client:
        account_path = prefix + "/admin/v1/service-accounts/" + a["id"]
        assert admin.patch(account_path, json={"max_concurrent_tasks": 1}).status_code == 401
        login(admin, prefix)
        assert admin.patch(account_path, json={"max_concurrent_tasks": True}).status_code == 422
        saved = admin.patch(account_path, json={"max_concurrent_tasks": 1}).raise_for_status().json()
        assert saved["max_concurrent_tasks"] == 1 and "token" not in saved

        fixture_path, other_path = "/agent/fixture/v1/tasks", "/agent/second/v1/tasks"
        first = client.post(fixture_path, json={"prompt": "hold first"}, headers=bearer(a)).raise_for_status().json()
        wait_task(client, first["id"], a["token"], terminal=False)
        second = client.post(other_path, json={"prompt": "hold second"}, headers=bearer(a)).raise_for_status().json()
        third = client.post(fixture_path, json={"prompt": "other account"}, headers=bearer(b)).raise_for_status().json()
        assert wait_task(client, third["id"], b["token"])["status"] == "completed"
        pending = other_path + "/" + second["id"]
        assert client.get(pending, headers=bearer(a)).raise_for_status().json()["status"] == "queued"
        admin.patch(account_path, json={"max_concurrent_tasks": 0}).raise_for_status()
        deadline = time.monotonic() + 5
        while client.get(pending, headers=bearer(a)).raise_for_status().json()["status"] == "queued":
            if time.monotonic() > deadline:
                pytest.fail("The new account limit did not release the queued task")
            time.sleep(0.05)
        assert client.get(pending, headers=bearer(a)).json()["status"] == "running"
        client.post(pending + "/cancel", headers=bearer(a)).raise_for_status()
        client.post(fixture_path + "/" + first["id"] + "/cancel", headers=bearer(a)).raise_for_status()


def test_manual_cleanup_preserves_history_and_skips_active_tasks(machine_client):
    client, app, a, _ = machine_client
    prefix = "/management/ops"
    route = prefix + "/admin/v1/resources/workspace-cleanup"
    path = "/agent/fixture/v1/tasks"
    with admin_client(app, prefix) as admin:
        assert admin.get(route).status_code == 401
        assert admin.post(route, json={"scope": "idle"}).status_code == 401
        login(admin, prefix)
        defaults = admin.get(route).raise_for_status().json()
        assert defaults == {"auto_cleanup": True, "machine_idle_seconds": 900, "tmp_idle_seconds": 3600}
        update = {"auto_cleanup": False, "tmp_idle_seconds": 120}
        saved = admin.patch(route, json=update).raise_for_status().json()
        assert saved == {**defaults, **update}

        record = client.post(path, json={"prompt": "work to preserve"}, headers=bearer(a)).raise_for_status().json()
        done = wait_task(client, record["id"], a["token"])
        workspace = done["workspace_url"] + "/v1/temporary"
        assert client.get(workspace).raise_for_status().json()["idle_seconds"] == 120
        busy = client.post(path, json={"prompt": "hold active"}, headers=bearer(a)).raise_for_status().json()
        wait_task(client, busy["id"], a["token"], terminal=False)
        assert admin.post(route, json={"scope": "expired"}).raise_for_status().json()["cleaned"] == 0
        assert admin.post(route, json={"scope": "idle"}).raise_for_status().json() == {
            "cleaned": 1, "skipped": 0, "failed": 0,
        }
        assert client.get(workspace).status_code == 410
        assert client.get(done["artifacts"][0]["download_url"], headers=bearer(a)).status_code == 404
        public = client.get(path + "/" + done["id"], headers=bearer(a)).raise_for_status().json()
        assert public["reply"] == done["reply"] and public["artifacts"] == [] and public["workspace_url"] is None
        detail = prefix + "/admin/v1/tasks/" + done["id"]
        assert admin.get(detail).raise_for_status().json()["output"]["reply"] == done["reply"]
        assert admin.get(detail + "/files").raise_for_status().json()["source"] == "snapshot"
        assert client.get(path + "/" + busy["id"], headers=bearer(a)).json()["status"] == "running"
        assert admin.post(route, json={"scope": "idle"}).raise_for_status().json()["cleaned"] == 0
        assert admin.post(prefix + "/admin/logout").status_code in {200, 204}
        assert admin.patch(route, json={"auto_cleanup": True}).status_code == 401


def test_group_model_update_is_atomic_and_preserves_omitted_settings(machine_app):
    app, _, _, _ = machine_app
    prefix = "/management/ops"
    group = prefix + "/admin/v1/agent-groups/models"
    agents = prefix + "/admin/v1/agents"
    store = app.state.store
    provider = store.create_provider("fixture provider", "https://model.example.invalid/v1", "fixture-key")
    main = store.add_model(provider["id"], "fixture-main")["id"]
    vision = store.add_model(provider["id"], "fixture-vision", vision=True)["id"]

    with admin_client(app, prefix) as admin:
        assert admin.patch(group, json={"group_name": "", "default_model_id": main}).status_code == 401
        login(admin, prefix)
        members = []
        for name in ("first", "second", "outside"):
            saved = admin.post(agents, json={
                "name": name, "slug": name, "description": "Synthetic agent",
                "group_name": "  Review  " if name != "outside" else "Other",
            }).raise_for_status().json()
            members.append(saved["id"])
        patch = {"group_name": "Review", "default_model_id": main, "default_vision_model_id": main}
        assert admin.patch(group, json=patch).status_code == 400
        assert admin.get(agents + "/" + members[0]).json()["default_model_id"] is None
        patch["default_vision_model_id"] = vision
        assert admin.patch(group, json=patch).raise_for_status().json() == {"updated": 2}
        for agent_id in members[:2]:
            actual = admin.get(agents + "/" + agent_id).raise_for_status().json()
            assert actual["group_name"] == "Review"
            assert (actual["default_model_id"], actual["default_vision_model_id"]) == (main, vision)
        assert admin.get(agents + "/" + members[2]).json()["default_model_id"] is None
        admin.patch(group, json={"group_name": "Review", "default_vision_model_id": None}).raise_for_status()
        actual = admin.get(agents + "/" + members[0]).raise_for_status().json()
        assert actual["default_model_id"] == main and actual["default_vision_model_id"] is None
