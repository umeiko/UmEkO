"""Isolated browser-test server. Never loads .env or calls a model provider."""

import argparse
from io import BytesIO
import os
import json
from pathlib import Path
import secrets
import threading
import time
from types import SimpleNamespace

import uvicorn
from PIL import Image

from umeko.config import ModelConfig, Settings
from umeko.host.obs_checkpoints import ObsObjects
from umeko.server import admin as admin_module
from umeko.host.identities import SCOPES
from umeko.host.identities import now
from umeko.server.__main__ import _serve_admin
from umeko.server.app import create_app
from umeko.skills import script_runner

MARKDOWN_SAMPLE = '''# 质检图片清单

本轮 **检查已完成**，以下是整理后的结果。

## 检查范围

- **图片路径**：`workspace/fig7_2.png`
- **来源**：用户上传的截图
  - 检查文字清晰度
  - 核对内容一致性

| 项目 | 结果 | 备注 |
| --- | --- | --- |
| 文字清晰度 | 通过 | 字体可辨认 |
| 内容一致性 | 通过 | 与说明一致 |

> 可以在右侧切换预览与原文，文件链接会打开对应内容。

## Python 示例

```python
def greet(name):
    print(f"Hello, {name}!")

greet("世界")
```

查看[数据表](workspace-file:attachments%2Ftable.csv)。
'''

DIRECTORY_SAMPLE = 'workspace/\n├── fig7_2.png (22.7 KB)\n└── reports/\n    └── output.md'


def inspection_records(service, store):
    owner = store.create_user("ui-history", "fixture-history-only")
    session = service.create_session(user_id=owner["id"], title="Saved conversation fixture")
    store.add_message(session.id, "user", "Earlier message")
    store.save_context_summary(session.id, "SAVED_CONTEXT_SUMMARY", 0)
    store.add_message(session.id, "user", "Saved question", json.dumps(["pasted.png"]))
    store.add_message(session.id, "assistant", MARKDOWN_SAMPLE)
    store.add_tool_event(session.id, "main", "list_dir", json.dumps(json.dumps({"directory": "workspace"})),
                         json.dumps(DIRECTORY_SAMPLE), "fixture-web-run")
    service.evict_session(session.id)
    account = service.identity_store.create("Inspection caller", sorted(SCOPES))
    definition = service.agent_registry.save({"slug": "inspection-fixture", "name": "Inspection Agent",
        "description": "Browser inspection fixture", "system_prompt": "SAVED_AGENT_INSTRUCTION", "skill_names": []})
    principal = {"user_id": account["user_id"], "scopes": sorted(SCOPES), "agent_id": definition["id"],
                 "agent_definition": definition}
    task = service.task_service.submit(principal, {"prompt": "SAVED_MACHINE_INPUT"}, source="mcp", caller_ip="192.0.2.15")
    snapshot = service.agent_registry.snapshot(definition)
    execution = service.create_session(user_id=account["user_id"], title="Saved machine fixture", agent_snapshot=snapshot)
    store.add_message(execution.id, "user", "SAVED_MACHINE_INPUT")
    reply = "## Saved result\n\n**SAVED_MACHINE_OUTPUT**\n\n```python\nprint('hello')\n```"
    store.add_message(execution.id, "assistant", reply)
    store.add_tool_event(execution.id, "subagent", "list_dir", '{"directory":"workspace"}', json.dumps(DIRECTORY_SAMPLE), "fixture-machine-run")
    with store.connect() as db:
        db.execute("UPDATE agent_sessions SET purpose='task' WHERE id=?", (execution.id,))
        db.execute("UPDATE service_tasks SET status='completed',session_id=?,run_id=?,reply=? WHERE id=?",
                   (execution.id, "fixture-machine-run", reply, task["id"]))
        service.task_service._event(db, task["id"], "task.completed", {"reply": reply})
    (execution.root / "generate" / "reports" / "empty").mkdir(parents=True)
    metadata_files = [execution.root / "attachments" / "pasted.png", execution.root / "workspace" / "data.txt",
                      execution.root / "generate" / "reports" / "result.html"]
    for path in metadata_files:
        path.write_bytes(b"PRIVATE_FILE_CONTENT")
    service.task_service.capture_files(task["id"])
    for path in metadata_files:
        path.unlink()  # The browser must display the persisted tree without file bodies.
    service.evict_session(execution.id)
    service.task_service._remove_staging(task["id"])
    failed = service.task_service.submit(principal, {"prompt": "FAILED_MACHINE_INPUT"}, source="a2a")
    with store.connect() as db:
        db.execute("UPDATE service_tasks SET status='failed',error=? WHERE id=?", ("FIXTURE_EXECUTION_ERROR", failed["id"]))
    service.task_service._remove_staging(failed["id"])
    service.agent_registry.save({**definition, "system_prompt": "CHANGED_AFTER_SUBMISSION"}, definition["id"])
    return {"session_id": session.id, "task_id": task["id"], "failed_task_id": failed["id"]}


def temporary_record(service, store):
    account = service.identity_store.create("Temporary workspace fixture", sorted(SCOPES))
    definition = service.agent_registry.save({"slug": "temporary-fixture", "name": "Temporary Agent",
        "description": "Temporary workspace browser fixture", "skill_names": ["doc-image-qc.md"]})
    principal = {"user_id": account["user_id"], "scopes": sorted(SCOPES), "agent_id": definition["id"], "agent_definition": definition}
    task = service.task_service.submit(principal, {"prompt": "TEMPORARY_INPUT"}, source="a2a")
    session = service.create_session(user_id=account["user_id"], title="Temporary conversation", agent_snapshot=service.agent_registry.snapshot(definition))
    store.add_message(session.id, "user", "TEMPORARY_INPUT")
    store.add_message(session.id, "assistant", "TEMPORARY_RESULT")
    (session.root / "generate" / "preview.md").write_text(MARKDOWN_SAMPLE, encoding="utf-8")
    (session.root / "attachments" / "sample.txt").write_text("UPLOADED_TEMPORARY_FILE", encoding="utf-8")
    with store.connect() as db:
        db.execute("UPDATE agent_sessions SET purpose='task' WHERE id=?", (session.id,))
        db.execute("UPDATE service_tasks SET status='completed',session_id=?,run_id='temporary-original-run',completed_at=?,reply=? WHERE id=?",
                   (session.id, now(), "TEMPORARY_RESULT", task["id"]))
    service.task_service.capture_files(task["id"])
    service.evict_session(session.id)
    service.task_service._remove_staging(task["id"])
    return {"path": "/TMP/" + task["workspace_token"], "session_id": session.id, "task_id": task["id"]}


def configure_filebed_fixture():
    modified = "2026-01-02T03:04:05.000Z"
    with BytesIO() as buffer:
        Image.new("RGB", (96, 64), (80, 150, 137)).save(buffer, format="PNG")
        picture = buffer.getvalue()
    content = {
        "releases/readme.html": b"<b>Release notes</b>\n", "releases/sample.png": picture,
        "releases/chromium.zip": b"fixture",
        "browser-approved.json": json.dumps({"releases/chromium.zip": "a" * 64}).encode(),
    }

    class Filebed:
        prefix = "browser-fixture"

        @staticmethod
        def put(key, source):
            content[key] = source.read_bytes()

        def list_folder(self, folder, marker, limit):
            folders = [] if folder else [SimpleNamespace(prefix=self.prefix + "/releases/")]
            files = [
                SimpleNamespace(key=f"{self.prefix}/{key}", size=len(value), lastModified=modified)
                for key, value in content.items() if folder and key.startswith(folder + "/")
            ]
            return SimpleNamespace(commonPrefixs=folders, contents=files, is_truncated=False, next_marker=None)

        @staticmethod
        def metadata(key):
            return SimpleNamespace(contentLength=len(content[key]), lastModified=modified)

        @staticmethod
        def read_prefix(key, limit):
            return content[key][:limit]

        @staticmethod
        def read(key, target, limit):
            target.write(content[key])

    os.environ["UMEKO_ADMIN_FILES_OBS_BUCKET"] = "synthetic-filebed"
    os.environ["UMEKO_ADMIN_FILES_OBS_PREFIX"] = "browser-fixture"
    os.environ["UMEKO_ADMIN_FILES_OBS_UPLOAD"] = "true"
    os.environ["UMEKO_ADMIN_BROWSER_APPROVAL_KEY"] = "browser-approved.json"
    ObsObjects.configured = staticmethod(lambda **options: Filebed())


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--admin-port", type=int, required=True)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--prefix", default="")
    parser.add_argument("--admin-prefix", default="")
    parser.add_argument("--public-url", default="")
    parser.add_argument("--configure-public-url", action="store_true")
    parser.add_argument("--filebed-fixture", action="store_true")
    args = parser.parse_args()
    directory = args.directory.resolve()
    # Skill source writes stay in the test directory, including Python scripts.
    os.environ["UMEKO_SKILL_DIR"] = str(directory / "skills")
    if args.filebed_fixture:
        configure_filebed_fixture()
    script_runner.skill_packs_dir = lambda: directory / "skills"
    settings = Settings(ModelConfig("fixture-text", "fixture-only", "https://example.invalid/v1"),
                        base_path=args.prefix, admin_base_path=args.admin_prefix,
                        ui_dir=os.getenv("UMEKO_UI_DIR"),
                        public_url=args.public_url if args.configure_public_url else None)
    app = create_app(settings, data_root=directory / "data", workspace_root=directory / "output")
    service, store = app.state.agent_service, app.state.store
    releases = service.data_root / "ops-files" / "releases"
    releases.mkdir(parents=True)
    (releases / "readme.txt").write_bytes(b"server file fixture")
    # Large enough to exercise pagination and cross-page trust selection.
    trust_fixture = directory / "skills/trust-fixture"
    (trust_fixture / "scripts").mkdir(parents=True)
    (trust_fixture / "SKILL.md").write_text("---\nname: trust-fixture\ndescription: Isolated browser fixture\n---\n# Fixture\n", encoding="utf-8")
    for index in range(205):
        (trust_fixture / "scripts" / f"unit-{index:03}.py").write_bytes(b"VALUE = 1\n")
    password = secrets.token_urlsafe(20)
    user = store.create_user("ui-admin", password, role="admin")
    retired_user = store.create_user("ui-retired-tools", "fixture-retired-tools")
    with store.connect() as db:
        db.execute("INSERT INTO user_tool_access VALUES (?,?,?)", (
            retired_user["id"], json.dumps(["write_working_doc", "read_working_doc"]), now()))
    provider = store.create_provider("FixtureProvider", "https://example.invalid/v1", "fixture-only")
    text = store.add_model(provider["id"],
                           "fixture-model-for-document-and-image-consistency-with-a-long-name", False)
    vision = store.add_model(provider["id"], "fixture-vision", True)
    store.set_active_model(text["id"])
    service.reload_config()

    def execute(session, run, user_input, paths):
        """Exercise real Run, persistence and SSE transport with deterministic events."""
        with session.lock:
            run.status = "running"
            run.emit("run.started")
            try:
                if "FAST_SYNC_TEST" in user_input:
                    store.add_message(session.id, "assistant", "FAST_SYNC_OK")
                    run.finish("completed", reply="FAST_SYNC_OK")
                    return
                if "MARKDOWN_TEST" in user_input:
                    chunks = (MARKDOWN_SAMPLE[:120], MARKDOWN_SAMPLE[120:380], MARKDOWN_SAMPLE[380:])
                    for chunk in chunks:
                        run.emit("assistant.delta", text=chunk)
                        time.sleep(.7)
                    store.add_message(session.id, "assistant", MARKDOWN_SAMPLE)
                    run.finish("completed", reply=MARKDOWN_SAMPLE)
                    return
                if "STOP_TEST" in user_input:
                    for _ in range(200):
                        if run.cancel_requested():
                            store.add_message(session.id, "assistant", "任务已停止。")
                            run.finish("cancelled", reply="任务已停止。")
                            return
                        time.sleep(.05)
                    raise AssertionError("Cancellation did not arrive")
                for i in range(20):
                    name = "list_dir" if i == 0 else "read_pack_file" if i == 1 else "fixture_tool"
                    params = {"directory": "workspace"} if i == 0 else {"index": i}
                    arguments = json.dumps(params)
                    run.emit("tool.started", name=name, arguments=arguments)
                    # Real event persistence JSON-encodes string arguments and results.
                    event_id = store.add_tool_event(session.id, "main", name,
                                                    arguments=json.dumps(arguments), run_id=run.id)
                    time.sleep(.06)
                    result = DIRECTORY_SAMPLE if i == 0 else MARKDOWN_SAMPLE if i == 1 else json.dumps({"ok": True, "index": i})
                    store.complete_tool_event(event_id, json.dumps(result))
                    run.emit("tool.completed", name=name, result=result)
                external = "EXTERNAL_SYNC_TEST" in user_input
                reply = "EXTERNAL_STREAM_UI_OK" if external else "STREAM_UI_OK"
                for text in ("EXTERNAL_STREAM_" if external else "STREAM_", "UI_", "OK"):
                    run.emit("assistant.delta", text=text)
                    time.sleep(.7)
                store.add_message(session.id, "assistant", reply)
                run.finish("completed", reply=reply)
            except Exception as exc:
                run.finish("failed", error=str(exc))
            finally:
                session.active_run_holder["run"] = None
                service.task_service.workspace_finished(session, run)

    service._execute_run = execute
    inspection = inspection_records(service, store)
    temporary = temporary_record(service, store)
    admin_app = admin_module.create_admin_app(settings, service, store,
                                             public_url=args.public_url or f"http://127.0.0.1:{args.port}{args.prefix}")
    (directory / "state.json").write_text(json.dumps({
        "username": user["username"], "password": password,
        "text_model": text["id"], "vision_model": vision["id"],
        "markdown_sample": MARKDOWN_SAMPLE,
        "directory_sample": DIRECTORY_SAMPLE,
        "inspection": inspection,
        "temporary": temporary,
    }), encoding="utf-8")
    threading.Thread(target=_serve_admin, args=(admin_app, "127.0.0.1", args.admin_port), daemon=True).start()
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="error", root_path=args.prefix)


if __name__ == "__main__":
    main()
