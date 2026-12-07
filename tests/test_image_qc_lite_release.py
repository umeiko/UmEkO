"""Verify the standalone Lite skill upload and text-only A2A delivery."""

import asyncio
from dataclasses import replace
from io import BytesIO
import json
from pathlib import Path
import re

from a2a import types as a2a
from a2a.client import ClientConfig, ClientFactory
from fastapi.testclient import TestClient
from google.protobuf.json_format import MessageToDict
import httpx
from PIL import Image
import pytest

from umeko.agent import UmekoAgent
from umeko.server.admin import create_admin_app

ROOT = Path(__file__).resolve().parents[1]
PACK = "doc-image-qc-lite"
SCRIPT = "image_spec.py"
RELEASE_SOURCE = ROOT / "skillhub" / PACK


def test_lite_checklist_matches_builtin():
    full = ROOT / "umeko" / "builtin_skills" / "doc-image-qc" / "references" / "checks.md"
    pattern = r"(?m)^\| ([CSNU]\d+) \|"
    expected = re.findall(pattern, full.read_text(encoding="utf-8"))
    actual = re.findall(pattern, (RELEASE_SOURCE / "SKILL.md").read_text(encoding="utf-8"))
    assert len(actual) == 18
    assert actual == expected


def upload_skill(admin, prefix):
    content = (RELEASE_SOURCE / "SKILL.md").read_text(encoding="utf-8")
    for route in ("skill-source", "default-skills"):
        admin.put(f"{prefix}/admin/v1/{route}/{PACK}.md", json={"content": content}).raise_for_status()
    script = (RELEASE_SOURCE / "scripts" / SCRIPT).read_text(encoding="utf-8")
    admin.put(f"{prefix}/admin/v1/skill-scripts/{PACK}/{SCRIPT}", json={"content": script}).raise_for_status()
    profile = json.loads((RELEASE_SOURCE / "agent-definition.json").read_text(encoding="utf-8"))
    admin.post(f"{prefix}/admin/v1/agents", json=profile).raise_for_status()
    return profile


def lite_chat(agent, prompt, images=None):
    assert agent._session.allowed_skill_packs == {PACK}
    skill = agent._skills["use_skill"].handler(name=PACK)
    assert "图文图片质检 Lite" in skill
    assert "从图找文，再从文找图" in skill
    assert "删掉图中的最后一步「确认并提交」，S2 判 FAIL" in skill
    assert "图中缺少这个实际操作节点，S2 同样判 FAIL" in skill
    original = agent._output_root / "attachments" / "source.img"
    before = original.read_bytes()
    result = agent._skills["run_skill_script"].handler(
        pack=PACK, script=SCRIPT,
        args='{"image_paths":["attachments/source.img","attachments/../test"],"max_edge":800}',
    )
    if "SCRIPT_TRUST_REJECTED" in result:
        text = "SCRIPT_TRUST_REJECTED"
    else:
        assert result.startswith("{"), result[:450]
        measured, invalid = json.loads(result)["results"]
        assert measured == {
            "image": "attachments/source.img", "size_bytes": len(before), "format": "PNG",
            "status": "WARN", "width": 1600, "height": 800, "pixels": 1280000, "exceeded": ["max_edge"],
        }
        assert invalid["status"] == "NA"
        text = "C4 WARN：原图 1600×800，长边超过 800 px"
    assert original.read_bytes() == before
    assert not list((agent._output_root / "generate").iterdir())
    agent._skills["submit_results"].handler(text=text, files=[])
    return text


async def call_a2a(endpoint, token, profile, image, expected):
    headers = {"Authorization": "Bearer " + token, "A2A-Version": "1.0"}
    async with httpx.AsyncClient(headers=headers, trust_env=False, timeout=15) as http:
        response = await http.get(endpoint + "/.well-known/agent-card.json")
        card = response.raise_for_status().json()
        assert [skill["id"] for skill in card["skills"]] == profile["skill_names"]
        assert card["supportedInterfaces"][0]["url"] == endpoint + "/a2a"
        client = await ClientFactory(ClientConfig(httpx_client=http, streaming=False)).create_from_url(endpoint)
        request = a2a.SendMessageRequest(message=a2a.Message(
            message_id=f"lite-{expected}", role=a2a.Role.ROLE_USER, parts=[
                a2a.Part(text="Check this synthetic image"),
                a2a.Part(raw=image, filename="source.img", media_type="image/png"),
            ],
        ))
        events = [event async for event in client.send_message(request)]
        task = next(event.task for event in events if event.HasField("task"))
        assert task.status.state == a2a.TaskState.TASK_STATE_COMPLETED
        assert [part.text for part in task.status.message.parts] == [expected]
        assert [artifact.artifact_id for artifact in task.artifacts] == ["response"]
        text_part, data_part = task.artifacts[0].parts
        assert text_part.text == expected
        result = MessageToDict(data_part.data)
        assert result["text"] == expected and result["files"] == []


@pytest.mark.parametrize("machine_app", ["", "/team/review"], indirect=True)
def test_lite_release_upload_script_gate_and_text_delivery(machine_server, monkeypatch):
    base, app, principal, _ = machine_server
    store = app.state.store
    service = app.state.agent_service
    store.create_user("test_owner", "synthetic-password", "admin")
    prefix = "/management/ops" if service.settings.base_path else ""
    admin_app = create_admin_app(replace(service.settings, admin_base_path=prefix), service, store)
    fixture = BytesIO()
    with Image.new("RGB", (1600, 800), (50, 100, 200)) as image:
        image.save(fixture, format="PNG")
    monkeypatch.setattr(UmekoAgent, "chat", lite_chat)

    with TestClient(admin_app) as admin:
        admin.post(prefix + "/admin/login", json={
            "username": "test_owner", "password": "synthetic-password",
        }).raise_for_status()
        profile = upload_skill(admin, prefix)
        endpoint = base.rsplit("/agent/", 1)[0] + f"/agent/{profile['slug']}"
        token = principal["token"]
        asyncio.run(call_a2a(endpoint, token, profile, fixture.getvalue(), "SCRIPT_TRUST_REJECTED"))
        trust = f"{prefix}/admin/v1/skill-security/{PACK}/scripts/{SCRIPT}"
        current = admin.get(trust).raise_for_status().json()["current"]["sha256"]
        assert admin.post(trust, json={"sha256": current}).raise_for_status().json()["trusted"]
        asyncio.run(call_a2a(endpoint, token, profile, fixture.getvalue(), "C4 WARN：原图 1600×800，长边超过 800 px"))
