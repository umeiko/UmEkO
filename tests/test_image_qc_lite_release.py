"""Verify the standalone Lite skill upload and text-only A2A delivery."""

import asyncio
from dataclasses import replace
import hashlib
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
EVIDENCE = "screenshot_evidence.py"
RELEASE_SOURCE = ROOT / "skillhub" / PACK


def test_lite_checklist_matches_builtin():
    full = ROOT / "umeko" / "builtin_skills" / "doc-image-qc" / "references" / "checks.md"
    pattern = r"(?m)^\| ([CSNU]\d+) \|"
    expected = re.findall(pattern, full.read_text(encoding="utf-8"))
    actual = re.findall(pattern, (RELEASE_SOURCE / "SKILL.md").read_text(encoding="utf-8"))
    assert len(actual) == 18
    assert actual == expected


def test_lite_upgrade_keeps_approved_image_spec_bytes():
    script = (RELEASE_SOURCE / "scripts" / SCRIPT).read_bytes()
    assert hashlib.sha256(script).hexdigest() == "4cf11654364632e22413490964f5eec213d57794fea03dee67a20996ec79100b"


def test_lite_s2_distinguishes_ambiguous_optional_steps_from_explicit_conflicts():
    text = (RELEASE_SOURCE / "SKILL.md").read_text(encoding="utf-8")
    rules = text.split("### S2 流程图双向核对", 1)[1].split("## 回复", 1)[0]
    full = ROOT / "umeko" / "builtin_skills" / "doc-image-qc" / "references" / "checks.md"
    full_rules = full.read_text(encoding="utf-8").split("### S2 流程图双向核对", 1)[1].split("## 组网图类", 1)[0]
    assert rules.strip() == full_rules.strip()
    assert "颜色只作线索" in rules and "按角色或阶段配色" in rules
    assert "条件必选" in rules and "是否允许跳过" in rules
    assert "副色节点缺图例且路径无法消歧" in rules
    assert "即使步骤名称和数量完全一致，也不能判 PASS 或 NA" in rules
    assert "「填写备注」。S2 判 WARN" in rules
    assert "「必须填写备注」，判 FAIL" in rules
    assert "正文明确「可选」，其余步骤也一致，可判 PASS" in rules


def test_lite_screenshot_grading_is_consistent_across_entry_and_agent():
    instructions = (RELEASE_SOURCE / "SKILL.md").read_text(encoding="utf-8")
    agent = json.loads((RELEASE_SOURCE / "agent-definition.json").read_text(encoding="utf-8"))
    for prompt in (instructions, agent["system_prompt"]):
        assert "任何疑点至少报 WARN" in prompt
    checks = instructions.split("### C1 / U3", 1)[1].split("### S2", 1)[0]
    assert "每次只给 `image_reasoning` 一张图" in checks
    assert "禁止透露正文预期" in checks and "第三次独立转录" in checks
    assert "曾冲突即保留至少 WARN" in checks and "中低置信度不得判通过" in checks
    assert "提示图标且无对应截图" in checks and "页签可见不等于已激活" in checks
    assert "逐字符比较" in checks and "单复数" in checks
    assert "不得用某个命中项替代其余项" in checks
    assert "场景不符 FAIL 和扩展名无法确认 WARN" in instructions


def test_lite_password_help_compares_constraints_not_literal_wording():
    text = (RELEASE_SOURCE / "SKILL.md").read_text(encoding="utf-8")
    rules = text.split("密码提示按实际约束比对。", 1)[1].split("\n\n", 1)[0]
    assert "密码帮助按 U7 判定" in text
    assert "范围相同时" in rules and "仅支持/可以包含" in rules and "字母/大小写字母" in rules
    assert "按集合比" in rules and "忽略顺序" in rules and "括号无需配对" in rules
    assert "符号模糊、转录冲突或范围不明只报 WARN" in rules
    assert "仅确证允许范围、必含类别或长度限制矛盾才报 FAIL" in rules
    assert "禁止投票" in text and "含竖线的字符集用表外代码块" in text


def upload_skill(admin, prefix):
    content = (RELEASE_SOURCE / "SKILL.md").read_text(encoding="utf-8")
    for route in ("skill-source", "default-skills"):
        admin.put(f"{prefix}/admin/v1/{route}/{PACK}.md", json={"content": content}).raise_for_status()
    for name in (SCRIPT, EVIDENCE):
        script = (RELEASE_SOURCE / "scripts" / name).read_text(encoding="utf-8")
        admin.put(f"{prefix}/admin/v1/skill-scripts/{PACK}/{name}", json={"content": script}).raise_for_status()
    profile = json.loads((RELEASE_SOURCE / "agent-definition.json").read_text(encoding="utf-8"))
    admin.post(f"{prefix}/admin/v1/agents", json=profile).raise_for_status()
    return profile


def lite_chat(agent, prompt, images=None):
    assert agent._session.allowed_skill_packs == {PACK}
    skill = agent._skills["use_skill"].handler(name=PACK)
    assert "图文图片质检 Lite" in skill
    assert "有疑点至少报 WARN" in skill
    assert "三次不同" in skill and "两次独立识别" in skill
    assert "保留所有具体疑点" in skill and EVIDENCE in skill
    assert "从图找文，再从文找图" in skill
    assert "必选性或适用条件对不清" in skill
    assert "图例原文" in skill and "填充色" in skill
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
        view = json.loads(agent._skills["run_skill_script"].handler(
            pack=PACK, script=EVIDENCE,
            args='{"image_path":"attachments/source.img","box":[0,0,40,20],"scale":4}',
        ))
        assert view["size"] == [160, 80]
        assert view["view"].startswith("workspace/qc-view-")
        removed = agent._skills["file_operate"].handler(operation="rm", path=view["view"])
        assert "已删除" in removed and not (agent._output_root / view["view"]).exists()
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
        for name in (SCRIPT, EVIDENCE):
            trust = f"{prefix}/admin/v1/skill-security/{PACK}/scripts/{name}"
            current = admin.get(trust).raise_for_status().json()["current"]["sha256"]
            assert admin.post(trust, json={"sha256": current}).raise_for_status().json()["trusted"]
        asyncio.run(call_a2a(endpoint, token, profile, fixture.getvalue(), "C4 WARN：原图 1600×800，长边超过 800 px"))
