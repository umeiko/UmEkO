import hashlib
import io
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from umeko.host.storage import Store
from umeko.host.virtual_workspace import DatabaseWorkspace, ObsBlobs, ROOTS, WorkspaceConflict
from umeko.skills.file_tools import build_file_tools
from umeko.skills.virtual_file_tools import build_virtual_file_tools


class FakeObs:
    """SDK-shaped test double, not a live OBS integration."""

    def __init__(self):
        self.objects = {}
        self.fail = False

    def putContent(self, bucket, key, stream):
        if self.fail:
            return SimpleNamespace(status=503)
        self.objects[bucket, key] = stream.read()
        return SimpleNamespace(status=200)

    def getObject(self, bucket, key, *, loadStreamInMemory):
        assert not loadStreamInMemory
        return SimpleNamespace(status=200, body=SimpleNamespace(response=io.BytesIO(self.objects[bucket, key])))


def tools(items):
    return {tool.name: tool for tool in items}


def local_tools(root):
    for name in ROOTS:
        (root / name).mkdir(parents=True)
    stub = SimpleNamespace(output_dir=root / "generate",
                           create_skill=lambda **_: None, list_skill_packs=None, use_skill=None)
    return tools(build_file_tools(stub, None, readable_root=root,
                                  readable_roots=tuple(root / name for name in ROOTS)))


def run_sequence(skills):
    def call(name, **args):
        out = skills[name].handler(**args)
        assert isinstance(out, str) and not out.startswith("错误："), out
        return out

    call("write_file", path="generate/story.txt", content="old marker")
    assert call("read_document", path="generate/story.txt") == "old marker"
    call("replace_in_file", path="generate/story.txt", old_text="old", new_text="new")
    assert "story.txt" in call("find_files", keyword="story", directory="generate")
    assert "new marker" in call("grep_files", pattern="new marker", directory="generate")
    call("file_operate", operation="mkdir", path="workspace/docs")
    call("file_operate", operation="cp", path="generate/story.txt", target="workspace/docs/copy.txt")
    call("file_operate", operation="mv", path="workspace/docs/copy.txt", target="workspace/docs/final.txt")
    assert "final.txt" in call("list_dir", directory="workspace")
    assert call("read_document", path="workspace/docs/final.txt") == "new marker"
    call("file_operate", operation="rm", path="generate/story.txt")


@pytest.mark.parametrize("use_obs", [False, True])
def test_file_tools_match_disk_and_fresh_instance_reads_updates(tmp_path, test_database_url, use_obs):
    store = Store(tmp_path / "virtual.sqlite3", database_url=test_database_url)
    fake = FakeObs()
    obs = ObsBlobs(fake, "private-test", namespace="fake-test") if use_obs else None
    token = uuid4().hex
    ws = DatabaseWorkspace(store, token, blobs=obs)
    virtual = tools(build_virtual_file_tools(ws))
    disk = local_tools(tmp_path / "disk")
    for name, tool in virtual.items():
        assert tool.parameters == disk[name].parameters
    run_sequence(disk)
    run_sequence(virtual)
    first = DatabaseWorkspace(Store(tmp_path / "virtual.sqlite3", database_url=test_database_url), token, blobs=obs)
    assert first.read_file("workspace/docs/final.txt") == (tmp_path / "disk/workspace/docs/final.txt").read_bytes()
    first.put_file("attachments/binary.bin", b"\0\xff")
    assert ws.read_file("attachments/binary.bin") == b"\0\xff"
    with pytest.raises(FileNotFoundError):
        ws.read_file("generate/story.txt")
    if use_obs:
        with store.connect() as db:
            assert db.execute("SELECT COUNT(*) FROM experimental_workspace_objects").fetchone()[0] == 0
        digest = hashlib.sha256(b"\0\xff").hexdigest()
        assert fake.objects["private-test", f"umeko-experimental/{token}/{digest}"] == b"\0\xff"


def test_conflicts_failures_and_isolation(tmp_path, test_database_url):
    database = Store(tmp_path / "conflict.sqlite3", database_url=test_database_url)
    fake = FakeObs()
    obs = ObsBlobs(fake, "private-test", namespace="same")
    workspace = DatabaseWorkspace(database, uuid4().hex, blobs=obs)
    other = DatabaseWorkspace(database, uuid4().hex, blobs=obs)
    base = workspace.snapshot()
    workspace.put_file("generate/saved.txt", b"winner")
    with pytest.raises(WorkspaceConflict):
        workspace.commit(base, {**base.entries, "generate/stale.txt": b"stale"})
    with pytest.raises(FileNotFoundError):
        workspace.read_file("generate/stale.txt")
    assert other.snapshot().revision == 0
    fake.fail = True
    with pytest.raises(OSError):
        workspace.put_file("generate/fail.txt", b"unpublished")
    assert workspace.snapshot().revision == 1
    assert workspace.read_file("generate/saved.txt") == b"winner"
    with pytest.raises(ValueError):
        DatabaseWorkspace(database, workspace.workspace_id)
    file_tools = tools(build_virtual_file_tools(workspace))
    write = file_tools["write_file"].handler
    assert write(path="../escape.txt", content="no").startswith("错误：")
    assert write(path="generate/CON.txt", content="no").startswith("错误：")
    assert write(path="generate/child.txt:secret", content="no").startswith("错误：")
    assert write(path="client/skills/pack/scripts/new.py", content="no").startswith("错误：")
    assert workspace.snapshot().revision == 1


@pytest.mark.parametrize("protocol", ["a2a", "mcp"])
def test_protocol_completion_publishes_checkpoint(machine_server, tmp_path, protocol):
    import asyncio
    import httpx
    import httpx2
    from a2a import types as a2a
    from a2a.client import ClientConfig, ClientFactory
    from mcp.client import Client
    from mcp.client.streamable_http import streamable_http_client
    from umeko.host.virtual_workspace import VirtualTaskCheckpoint

    base, app, account, _ = machine_server
    fake = FakeObs()
    obs = ObsBlobs(fake, "private-test", namespace="wire-test")
    path = tmp_path / "checkpoints.sqlite3"
    app.state.task_service.experimental_checkpoint = VirtualTaskCheckpoint(Store(path), blobs=obs)
    token = account["token"]

    async def submit():
        if protocol == "a2a":
            async with httpx.AsyncClient(headers={"Authorization": "Bearer " + token, "A2A-Version": "1.0"},
                                         trust_env=False) as http:
                client = await ClientFactory(ClientConfig(httpx_client=http, streaming=False)).create_from_url(base)
                message = a2a.Message(message_id="vfs-wire", role=a2a.Role.ROLE_USER,
                                      parts=[a2a.Part(text="checkpoint fixture")])
                events = [e async for e in client.send_message(a2a.SendMessageRequest(message=message))]
                task_id = next(e.task.id for e in events if e.HasField("task"))
                result = await client.get_task(a2a.GetTaskRequest(id=task_id))
                assert result.status.state == a2a.TaskState.TASK_STATE_COMPLETED
                return task_id
        async with httpx2.AsyncClient(headers={"Authorization": "Bearer " + token}, trust_env=False) as http:
            async with Client(streamable_http_client(base + "/mcp", http_client=http), cache=None) as client:
                result = await client.call_tool("submit_task", {"prompt": "checkpoint fixture"})
                assert not result.is_error
                task = result.structured_content
                for _ in range(100):
                    result = await client.call_tool("get_task", {"task_id": task["id"]})
                    task = result.structured_content
                    if task["status"] in {"completed", "failed", "cancelled"}:
                        break
                    await asyncio.sleep(.05)
                assert task["status"] == "completed"
                return task["id"]

    task_id = asyncio.run(submit())
    second = VirtualTaskCheckpoint(Store(path), blobs=ObsBlobs(fake, "private-test", namespace="wire-test"))
    assert second.workspace(task_id).read_file("generate/report.txt") == b"Processed: checkpoint fixture"


def test_native_text_skills_do_not_create_projection(tmp_path, monkeypatch):
    from umeko.skills import virtual_file_tools

    def no_disk(*_args, **_kwargs):
        pytest.fail("native text tool must not materialize a workspace")

    monkeypatch.setattr(virtual_file_tools, "TemporaryDirectory", no_disk)
    workspace = DatabaseWorkspace(Store(tmp_path / "native.sqlite3"), uuid4().hex)
    skills = tools(build_virtual_file_tools(workspace))
    assert skills["write_file"].handler(path="note.txt", content="old").startswith("文件已写入")
    assert skills["replace_in_file"].handler(path="note.txt", old_text="old",
                                               new_text="new").startswith("已在")
    assert skills["read_document"].handler(path="generate/note.txt") == "new"
