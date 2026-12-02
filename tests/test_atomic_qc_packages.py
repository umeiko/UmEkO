"""Check release upload, Agent Card disclosure, and the actual resize script."""
import asyncio
from dataclasses import replace
from hashlib import sha256
from io import BytesIO
import json
import os
from zipfile import ZipFile

from a2a import types as a2a
from a2a.client import ClientConfig, ClientFactory
from fastapi.testclient import TestClient
import httpx
from PIL import Image
import pytest

from scripts.package_atomic_qc import package
from umeko.agent import UmekoAgent
from umeko.server.admin import create_admin_app

RESIZE = "qc-image-resize"
SCRIPT = "resize_image.py"


def upload_release(admin, prefix, archive_path):
    with ZipFile(archive_path) as archive:
        profiles = json.loads(archive.read("agent-definitions.json"))
        assert len(profiles) == 12
        for profile in profiles:
            name = profile["slug"]
            content = archive.read(f"admin-upload/{name}.md")
            assert content == archive.read(f"skills/{name}/SKILL.md")
            for route in ("skill-source", "default-skills"):
                admin.put(f"{prefix}/admin/v1/{route}/{name}.md",
                          json={"content": content.decode("utf-8")}).raise_for_status()
            admin.post(f"{prefix}/admin/v1/agents", json=profile).raise_for_status()
        script = archive.read(f"skills/{RESIZE}/scripts/{SCRIPT}")
        admin.put(f"{prefix}/admin/v1/skill-scripts/{RESIZE}/{SCRIPT}",
                  json={"content": script.decode("utf-8")}).raise_for_status()
    return profiles, script


@pytest.mark.parametrize("machine_app", ["", "/team/review"], indirect=True)
def test_atomic_qc_release_installs_and_serves_a2a(machine_server, monkeypatch, tmp_path):
    base, app, principal, _ = machine_server
    store = app.state.store
    service = app.state.agent_service
    store.create_user("test_owner", "synthetic-password", "admin")
    prefix = "/management/ops" if service.settings.base_path else ""
    admin_app = create_admin_app(replace(service.settings, admin_base_path=prefix), service, store)
    fixture = BytesIO()
    with Image.new("RGBA", (1600, 800), (50, 100, 200, 128)) as image:
        image.save(fixture, format="PNG")

    def chat(agent, prompt, images=None):
        allowed = agent._session.allowed_skill_packs
        assert len(allowed) == 1
        name = next(iter(allowed))
        instructions = agent._skills["use_skill"].handler(name=name)
        assert isinstance(instructions, str) and "# " in instructions and name in instructions
        text, files = name, []
        if name == RESIZE:
            result = agent._skills["run_skill_script"].handler(
                pack=name, script=SCRIPT, args='{"source_path":"attachments/source.img","max_edge":800}',
            )
            if "SCRIPT_TRUST_REJECTED" in result:
                text = "SCRIPT_TRUST_REJECTED"
            else:
                assert result.startswith("{"), result[:450]
                details = json.loads(result.splitlines()[0])
                assert details["original"]["width"] == 1600
                text = "resized"
                files = [{"path": details["output"]["output_path"]}]
        agent._skills["submit_results"].handler(text=text, files=files)
        return text

    monkeypatch.setattr(UmekoAgent, "chat", chat)
    urls = {}
    async def exercise(profiles, expected_resize):
        headers = {"Authorization": "Bearer " + principal["token"], "A2A-Version": "1.0"}
        async with httpx.AsyncClient(headers=headers, trust_env=False, timeout=15) as http:
            for profile in profiles:
                slug = profile["slug"]
                endpoint = base.rsplit("/agent/", 1)[0] + f"/agent/{slug}"
                card = (await http.get(endpoint + "/.well-known/agent-card.json")).json()
                assert [skill["id"] for skill in card["skills"]] == profile["skill_names"]
                assert card["supportedInterfaces"][0]["url"] == endpoint + "/a2a"
                client = await ClientFactory(ClientConfig(httpx_client=http, streaming=False)).create_from_url(endpoint)
                parts = [a2a.Part(text="Synthetic review")]
                if slug == RESIZE:
                    parts.append(a2a.Part(raw=fixture.getvalue(), filename="source.img", media_type="image/png"))
                request = a2a.SendMessageRequest(message=a2a.Message(
                    message_id=f"{slug}-{expected_resize}", role=a2a.Role.ROLE_USER, parts=parts))
                events = [event async for event in client.send_message(request)]
                task = next(event.task for event in events if event.HasField("task"))
                assert task.status.state == a2a.TaskState.TASK_STATE_COMPLETED, task.status.message.parts[0].text
                expected = expected_resize if slug == RESIZE else slug
                assert task.artifacts[0].parts[0].text == expected
                urls[slug] = [part.url for artifact in task.artifacts for part in artifact.parts if part.url]
                assert not urls[slug] or slug == RESIZE
                if expected == "resized":
                    result = await http.get(urls[slug][0])
                    assert result.status_code == 200
                    with Image.open(BytesIO(result.content)) as output:
                        assert output.size == (800, 400)
                        assert output.getpixel((100, 100))[3] == 128

    with TestClient(admin_app) as admin:
        admin.post(prefix + "/admin/login", json={
            "username": "test_owner", "password": "synthetic-password",
        }).raise_for_status()
        profiles, script = upload_release(admin, prefix, package(tmp_path / "release"))
        resize_profile = [profile for profile in profiles if profile["slug"] == RESIZE]
        asyncio.run(exercise(resize_profile, "SCRIPT_TRUST_REJECTED"))
        trust = f"{prefix}/admin/v1/skill-security/{RESIZE}/scripts/{SCRIPT}"
        stored_script = script if store.backend == "postgresql" else script.replace(b"\n", os.linesep.encode())
        script_hash = sha256(stored_script).hexdigest()
        assert admin.get(trust).json()["current"]["sha256"] == script_hash
        assert admin.post(trust, json={"sha256": script_hash}).json()["trusted"]
        asyncio.run(exercise(profiles, "resized"))
        assert len(urls) == 12
