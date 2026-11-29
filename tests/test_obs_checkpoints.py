from contextlib import contextmanager
import hashlib
import sqlite3
from types import SimpleNamespace
import zipfile

import pytest

from umeko.host.obs_checkpoints import CheckpointConflict, CheckpointError, Checkpoints, TaskInputs, pack, unpack


def test_roundtrip_exact_bytes_and_empty_directories(tmp_path):
    workspace = tmp_path / "source"
    (workspace / "empty").mkdir(parents=True)
    (workspace / "文件.txt").write_bytes(b"hello\r\n")
    target = tmp_path / "bundle.zip"
    pack({"workspace": workspace}, target)
    first = target.read_bytes()
    pack({"workspace": workspace}, target)
    assert first == target.read_bytes()
    unpack(target, tmp_path / "restore")
    assert (tmp_path / "restore/workspace/empty").is_dir()
    assert (tmp_path / "restore/workspace/文件.txt").read_bytes() == b"hello\r\n"


@pytest.mark.parametrize("member", ["workspace/../../outside", "workspace/back\\slash",
                                    "workspace/NUL.txt", "workspace/name:stream",
                                    "workspace/name.", "config/private.txt"])
def test_never_restore_outside_private_workspace(tmp_path, member):
    target = tmp_path / "bundle.zip"
    with zipfile.ZipFile(target, "w") as archive:
        archive.writestr("workspace/", b"")
        archive.writestr(member, b"data")
    with pytest.raises(CheckpointError):
        unpack(target, tmp_path / "restore")
    assert not (tmp_path / "restore").exists()


def test_reject_symlinks_before_upload(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "private"
    outside.write_bytes(b"private")
    try:
        (workspace / "link").symlink_to(outside)
    except (NotImplementedError, OSError):
        pytest.skip("symlinks unavailable")
    with pytest.raises(CheckpointError, match="link"):
        pack({"workspace": workspace}, tmp_path / "bundle.zip")


class InMemoryObjects:
    def __init__(self):
        self.data = {}

    def put(self, key, source):
        self.data[key] = source.read_bytes()

    def read(self, key, output, limit):
        payload = self.data[key]
        assert len(payload) <= limit
        output.write(payload)


def test_moving_to_new_replica_and_stale_publication(tmp_path):
    connection = sqlite3.connect(":memory:")

    class Connection:
        def lock_schema(self):
            pass

        def execute(self, *args):
            return connection.execute(*args)

    @contextmanager
    def connect():
        with connection:
            yield Connection()

    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute("CREATE TABLE agent_sessions(id TEXT PRIMARY KEY)")
    connection.execute("INSERT INTO agent_sessions VALUES ('sess_one')")
    connection.commit()
    objects = InMemoryObjects()

    def live_owner(_):
        pass
    first = Checkpoints(SimpleNamespace(store=SimpleNamespace(connect=connect), require_owner=live_owner), objects)
    second = Checkpoints(SimpleNamespace(store=first.store, require_owner=live_owner), objects)
    root_a = tmp_path / "replica-a"
    root_a.mkdir()
    (root_a / "report.txt").write_bytes(b"first")
    old = first.publish("sess_one", None, {"generate": root_a})
    root_b = tmp_path / "replica-b"
    second.restore("sess_one", second.current("sess_one"), root_b)
    assert (root_b / "generate/report.txt").read_bytes() == b"first"
    (root_b / "generate/report.txt").write_bytes(b"second")
    new = second.publish("sess_one", old, {"generate": root_b / "generate"})
    (root_a / "report.txt").write_bytes(b"stale")
    with pytest.raises(CheckpointConflict):
        first.publish("sess_one", old, {"generate": root_a})
    assert first.current("sess_one") == new
    objects.data[second._key("sess_one", new.digest)] = b"0" * new.size
    with pytest.raises(CheckpointError, match="SHA-256"):
        first.restore("sess_one", new, tmp_path / "corrupt")
    assert not (tmp_path / "corrupt").exists()


def test_postgresql_checkpoint_lease_and_atomic_metadata(tmp_path, test_database_url):
    if not test_database_url:
        pytest.skip("PostgreSQL checkpoint integration")
    from umeko.host.replicas import ReplicaLeaseLost, ReplicaRuntime
    from umeko.host.storage import Store

    store = Store(tmp_path / "unused.sqlite3", database_url=test_database_url)
    first = ReplicaRuntime(store, tmp_path / "data", tmp_path / "skills")
    second = ReplicaRuntime(store, tmp_path / "data", tmp_path / "skills")
    user = store.create_user("obs-checkpoint-fixture", "fixture-password")
    store.save_session("sess_obs", user["id"], "initial")
    work = tmp_path / "work"
    work.mkdir()
    (work / "data.txt").write_bytes(b"before")
    objects = InMemoryObjects()
    first.start()
    try:
        second.start()
        try:
            source, destination = Checkpoints(first, objects), Checkpoints(second, objects)
            rev = source.publish("sess_obs", None, {"workspace": work})
            (work / "data.txt").write_bytes(b"after")
            prepared = source.prepare("sess_obs", rev, {"workspace": work})
            with pytest.raises(ValueError, match="rollback fixture"):
                with store.connect() as db:
                    db.execute("UPDATE agent_sessions SET title=? WHERE id=?", ("failed", "sess_obs"))
                    source.commit("sess_obs", rev, prepared, connection=db)
                    raise ValueError("rollback fixture")
            assert store.session_by_id("sess_obs")["title"] == "initial"
            assert destination.current("sess_obs") == rev
            first.stop()
            with pytest.raises(ReplicaLeaseLost):
                source.commit("sess_obs", rev, prepared)
            with store.connect() as db:
                closed = destination.commit("sess_obs", rev, prepared, connection=db)
                db.execute("UPDATE agent_sessions SET title=? WHERE id=?", ("committed", "sess_obs"))
            destination.restore("sess_obs", closed, tmp_path / "new-replica")
            assert (tmp_path / "new-replica/workspace/data.txt").read_bytes() == b"after"
            assert store.session_by_id("sess_obs")["title"] == "committed"
        finally:
            second.stop()
    finally:
        if not first._stop.is_set():
            first.stop()


def test_task_inputs_are_available_on_a_different_worker_and_verified():
    objects = InMemoryObjects()
    writer, reader = TaskInputs(objects), TaskInputs(objects)
    task_id = "task_" + "a" * 32
    data = b"exact staged bytes"
    digest = hashlib.sha256(data).hexdigest()
    writer.store_inputs(task_id, [data, b""])
    assert reader.read_input(task_id, 0, digest, len(data)) == data
    assert reader.read_input(task_id, 1, hashlib.sha256(b"").hexdigest(), 0) == b""
    objects.data[reader._key(task_id, 0, digest)] = b"?" * len(data)
    with pytest.raises(CheckpointError, match="integrity"):
        reader.read_input(task_id, 0, digest, len(data))


def test_worker_reads_staged_input_without_local_submission_directory(machine_app, tmp_path):
    import base64
    import time

    from umeko.host.tasks import TaskService

    app, account, _, settings = machine_app
    principal = {**app.state.identity_store.authenticate(account["token"]),
                 "agent_id": app.state.fixture_agent["id"],
                 "agent_definition": app.state.fixture_agent}
    objects = InMemoryObjects()
    writer = TaskService(app.state.agent_service, settings, input_objects=TaskInputs(objects))
    worker = TaskService(app.state.agent_service, settings, input_objects=TaskInputs(objects))
    writer.root, worker.root = tmp_path / "writer-inputs", tmp_path / "worker-inputs"
    writer.root.mkdir()
    worker.root.mkdir()
    row = writer.submit(principal, {"prompt": "inspect", "files": [{
        "name": "input.txt", "content_base64": base64.b64encode(b"remote input").decode(),
    }]})
    assert not list(writer.root.iterdir())
    worker.start()
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            result = worker.get(principal, row["id"])
            if result["status"] in {"completed", "failed"}:
                break
            time.sleep(0.03)
        assert result["status"] == "completed", result
        assert "remote input" in result["reply"]
        assert not list(worker.root.iterdir())
    finally:
        worker.stop()
        app.state.agent_service.run_manager.shutdown()


def test_slow_input_upload_does_not_block_independent_cancellation(machine_app):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from umeko.host.tasks import TaskService

    app, account, _, settings = machine_app
    principal = {**app.state.identity_store.authenticate(account["token"]),
                 "agent_id": app.state.fixture_agent["id"],
                 "agent_definition": app.state.fixture_agent}
    began, release = Event(), Event()

    class SlowObjects(InMemoryObjects):
        def put(self, key, source):
            began.set()
            assert release.wait(10)
            super().put(key, source)

    objects = SlowObjects()
    writer = TaskService(app.state.agent_service, settings, input_objects=TaskInputs(objects))
    other = TaskService(app.state.agent_service, settings, input_objects=TaskInputs(objects))
    old = other.submit(principal, {"prompt": "independent"})
    with ThreadPoolExecutor(max_workers=2) as pool:
        uploading = pool.submit(writer.submit, principal, {"prompt": "slow", "files": [{
            "name": "input.txt", "content_base64": "Zml4dHVyZQ==",
        }]})
        try:
            assert began.wait(5)
            cancellation = pool.submit(other.cancel, principal, old["id"])
            assert cancellation.result(timeout=3)["status"] == "cancelled"
        finally:
            release.set()
        assert uploading.result(timeout=5)["status"] == "queued"


def test_result_download_recovers_after_worker_scratch_is_removed(machine_app, tmp_path):
    from shutil import rmtree

    from fastapi.testclient import TestClient

    from conftest import wait_task

    app, account, other_account, settings = machine_app
    service, tasks = app.state.agent_service, app.state.task_service
    # Real lease fencing is exercised separately using ReplicaRuntime.
    store = Checkpoints(SimpleNamespace(store=service.store, require_owner=lambda db: None), InMemoryObjects())
    tasks.result_checkpoints = store
    read_app = app
    if settings.database_url:
        from umeko.server.app import create_app

        read_app = create_app(settings, data_root=tmp_path / "reader-data", workspace_root=tmp_path / "reader-out")
        read_service = read_app.state.agent_service
        read_app.state.task_service.result_checkpoints = Checkpoints(
            SimpleNamespace(store=read_service.store, require_owner=lambda db: None), store.objects)
    headers = {"Authorization": "Bearer " + account["token"]}
    denied = {"Authorization": "Bearer " + other_account["token"]}
    with TestClient(app, base_url="http://127.0.0.1") as client:
        submitted = client.post("/agent/fixture/v1/tasks", headers=headers,
                                json={"prompt": "persist this report"}).json()
        task_id = submitted["id"]
        result = wait_task(client, task_id, account["token"])
        assert result["status"] == "completed", result
        with service.store.connect() as db:
            row = db.execute("SELECT user_id,session_id FROM service_tasks WHERE id=?", (task_id,)).fetchone()
        scratch = service.data_root / "users" / row["user_id"] / "sessions" / row["session_id"]
        rmtree(scratch)
        url = result["artifacts"][0]["download_url"]
        # The second HTTP app need not run workers to serve committed files.
        reader = client if read_app is app else TestClient(read_app, base_url="http://127.0.0.1")
        assert reader.get(url, headers=denied).status_code == 404
        response = reader.get(url, headers=headers)
        assert response.status_code == 200, response.text
        assert response.content == b"Processed: persist this report"
        manifest = reader.get(f"/agent/fixture/v1/tasks/{task_id}/results", headers=headers).json()
        file_id = manifest["files"][0]["file_id"]
        numbered = reader.get(f"/agent/fixture/v1/tasks/{task_id}/files/{file_id}/content", headers=headers)
        assert numbered.content == response.content
        revision = store.current(row["session_id"])
        store.objects.data[store._key(row["session_id"], revision.digest)] = b"x" * revision.size
        assert reader.get(url, headers=headers).status_code == 503
        if read_app is not app:
            reader.close()
            read_app.state.agent_service.run_manager.shutdown()


def test_attachment_ids_follow_checkpoint_across_local_roots(tmp_path):
    from umeko.host.storage import Store

    store = Store(tmp_path / "store.sqlite")
    user = store.create_user("attachment-owner", "fixture-password")
    store.save_session("sess_attachments", user["id"], "report")
    first, second = tmp_path / "writer", tmp_path / "reader"
    for root in (first, second):
        (root / "attachments").mkdir(parents=True)
        (root / "attachments/report.txt").write_bytes(b"attachment")
    store.add_session_file("sess_attachments", "file_one", first / "attachments/report.txt", workspace_root=first)
    assert store.session_files("sess_attachments", workspace_root=second) == {
        "file_one": second / "attachments/report.txt",
    }
    store.add_session_file("sess_attachments", "file_legacy", first / "attachments/report.txt")
    assert "file_legacy" not in store.session_files("sess_attachments", workspace_root=second)
    target = second / "attachments/renamed.txt"
    (second / "attachments/report.txt").rename(target)
    store.rewrite_session_file_paths("sess_attachments", second / "attachments/report.txt", target,
                                     workspace_root=second)
    assert store.session_files("sess_attachments", workspace_root=second) == {"file_one": target}


def test_session_handoff_keeps_original_private_trust_outside_execution_tree(tmp_path):
    from umeko.host.obs_checkpoints import SessionWorkspace
    from umeko.host.storage import Store

    db = Store(tmp_path / "store.sqlite")
    user = db.create_user("handoff-owner", "fixture-password")
    db.save_session("sess_handoff", user["id"], "handoff")
    objects = InMemoryObjects()
    source = Checkpoints(SimpleNamespace(store=db, require_owner=lambda db: None), objects)
    target = Checkpoints(SimpleNamespace(store=db, require_owner=lambda db: None), objects)
    root_a, trust_a = tmp_path / "a" / "session", tmp_path / "a" / "private"
    for name in ("workspace", "attachments", "generate", "client"):
        (root_a / name).mkdir(parents=True)
    trust_a.mkdir()
    (root_a / "workspace" / "report.txt").write_bytes(b"committed")
    (trust_a / "original.json").write_bytes(b"original approval bytes")
    prepared = SessionWorkspace(source).prepare("sess_handoff", None, root_a, trust_a)
    revision = source.commit("sess_handoff", None, prepared)

    root_b, trust_b = tmp_path / "b" / "session", tmp_path / "b" / "private"
    root_b.mkdir(parents=True)
    (root_b / "scratch.txt").write_bytes(b"abandoned")
    trust_b.mkdir()
    (trust_b / "stale.json").write_bytes(b"stale")
    destination = SessionWorkspace(target)
    destination.recover("sess_handoff", revision, root_b, trust_b)
    assert (root_b / "workspace" / "report.txt").read_bytes() == b"committed"
    assert not (root_b / "scratch.txt").exists()
    assert {p.name for p in trust_b.iterdir()} == {"original.json"}
    assert (trust_b / "original.json").read_bytes() == b"original approval bytes"
    assert not (root_b / "skill_trust").exists()

    objects.data[target._key("sess_handoff", revision.digest)] = b"x" * revision.size
    with pytest.raises(CheckpointError):
        destination.recover("sess_handoff", revision, root_b, trust_b)
    assert (root_b / "workspace" / "report.txt").read_bytes() == b"committed"
    assert (trust_b / "original.json").read_bytes() == b"original approval bytes"


def test_replica_leases_start_on_separate_roots_with_one_object_namespace(tmp_path, test_database_url):
    if not test_database_url:
        pytest.skip("PostgreSQL replica integration")
    from umeko.host.replicas import ReplicaRuntime
    from umeko.host.storage import Store

    class FixtureObjects:
        def __init__(self, namespace="a" * 64, available=True):
            self.namespace, self.available = namespace, available

        def check(self):
            if not self.available:
                raise OSError("fixture object service unavailable")

    db = Store(tmp_path / "unused.sqlite", database_url=test_database_url)
    first = ReplicaRuntime(db, tmp_path / "first-data", tmp_path / "first-skills", object_store=FixtureObjects())
    second = ReplicaRuntime(db, tmp_path / "second-data", tmp_path / "second-skills", object_store=FixtureObjects())
    first.start()
    try:
        second.start()
        try:
            assert first.ready() and second.ready()
            assert not list(tmp_path.rglob(".umeko-replica-volume-*"))
            with pytest.raises(RuntimeError, match="does not match"):
                ReplicaRuntime(db, tmp_path / "c", tmp_path / "k", object_store=FixtureObjects("b" * 64))
            with pytest.raises(RuntimeError, match="Database is registered"):
                ReplicaRuntime(db, tmp_path / "c", tmp_path / "k")
            with pytest.raises(RuntimeError, match="probe failed"):
                ReplicaRuntime(db, tmp_path / "c", tmp_path / "k", object_store=FixtureObjects(available=False))
        finally:
            second.stop()
    finally:
        first.stop()


def test_application_continues_session_after_replica_and_disk_loss(tmp_path, test_database_url, monkeypatch):
    if not test_database_url:
        pytest.skip("PostgreSQL replica integration")
    from shutil import rmtree
    import time

    from fastapi.testclient import TestClient

    from umeko.agent import UmekoAgent
    from umeko.config import ModelConfig, Settings
    from umeko.server.app import create_app

    class ObjectsFixture(InMemoryObjects):
        namespace = "c" * 64

        def check(self):
            pass

    def chat(agent, prompt, images=None):
        out = agent._output_root
        assert (out / "attachments" / "fixture.txt").read_bytes() == b"fixture bytes"
        if prompt.startswith("continue"):
            assert (out / "generate" / "report.txt").read_bytes() == b"first replica"
            (out / "generate" / "report.txt").write_bytes(b"second replica")
        else:
            (out / "generate" / "report.txt").write_bytes(b"first replica")
        return "verified"

    monkeypatch.setattr(UmekoAgent, "chat", chat)
    settings = Settings(ModelConfig("fixture", "synthetic", "https://unused.invalid"),
                        database_url=test_database_url, replica_mode=True)
    objects = ObjectsFixture()
    monkeypatch.setenv("UMEKO_SKILL_DIR", str(tmp_path / "skills-a"))
    first = create_app(settings, data_root=tmp_path / "data-a", workspace_root=tmp_path / "out-a", object_store=objects)
    monkeypatch.setenv("UMEKO_SKILL_DIR", str(tmp_path / "skills-b"))
    second = create_app(settings, data_root=tmp_path / "data-b", workspace_root=tmp_path / "out-b", object_store=objects)

    def wait(service, run):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            state = service.get_run(run.id)
            if state.finished:
                assert state.status == "completed", state.error
                return
            time.sleep(.025)
        pytest.fail("run did not finish")

    with TestClient(first):
        a = first.state.agent_service
        owner = a.store.create_user("two-local-roots", "fixture-password")
        session = a.create_session(user_id=owner["id"])
        file_id, _ = a.save_file(session.id, "fixture.txt", b"fixture bytes")
        wait(a, a.create_run(session.id, "start", [file_id]))
    rmtree(tmp_path / "data-a")
    with TestClient(second):
        b = second.state.agent_service
        wait(b, b.create_run(session.id, "continue", [file_id]))
        state = b.get_session(session.id)
        assert state.root.is_relative_to(tmp_path / "data-b")
        assert (state.root / "generate" / "report.txt").read_bytes() == b"second replica"
        assert not (state.root / "skill_trust").exists()
        assert not list(tmp_path.rglob(".umeko-replica-volume-*"))


def _assert_inflight_workspace_reads(client, peer, route):
    for reader in (client, peer, client, peer):
        tree = reader.get(route + "/tree")
        assert tree.status_code == 200, tree.text
        assert "report.txt" in tree.text and "draft.html" not in tree.text
        assert reader.get(route + "/files/raw/generate/draft.html").status_code == 404
        assert reader.get(route + "/files/content", params={"path": "generate/report.txt"}).content == b"original"


def _assert_published_workspace_reads(client, peer, route):
    for reader in (peer, client, peer, client):
        tree = reader.get(route + "/tree")
        assert tree.status_code == 200 and "draft.html" in tree.text
        assert b"style.css" in reader.get(route + "/files/raw/generate/draft.html").content
        assert reader.get(route + "/files/raw/generate/style.css").content == b"body {}"
        assert reader.get(route + "/files/download", params={"path": "generate/style.css"}).content == b"body {}"
    for _ in range(5):
        error = peer.get(route + "/files/raw/generate/style.css", headers={"Range": "bytes=900-999"})
        assert error.status_code == 416
    assert peer.get(route + "/files/raw/generate/style.css").content == b"body {}"


def test_machine_workspace_capability_continues_on_clean_replica(tmp_path, test_database_url, monkeypatch):
    if not test_database_url:
        pytest.skip("PostgreSQL replica integration")
    from shutil import rmtree
    from threading import Event
    from urllib.parse import urlsplit

    from fastapi.testclient import TestClient

    from conftest import wait_task
    from umeko.agent import UmekoAgent
    from umeko.config import ModelConfig, Settings
    from umeko.host.identities import SCOPES
    from umeko.host.obs_checkpoints import ObsObjects
    from umeko.server.app import create_app

    class ObjectsFixture(InMemoryObjects):
        namespace = "d" * 64

        def check(self):
            pass

    draft_written, release_draft = Event(), Event()

    def chat(agent, prompt, images=None):
        report = agent._output_root / "generate" / "report.txt"
        if prompt.startswith("hold"):
            generate = report.parent
            (generate / "draft.html").write_text('<link rel="stylesheet" href="style.css">', encoding="utf-8")
            (generate / "style.css").write_bytes(b"body {}")
            draft_written.set()
            assert release_draft.wait(20), "Test did not release the active run"
            note = b"original"
        elif prompt.startswith("continue"):
            assert report.read_bytes() == b"original"
            note = b"continued"
        else:
            note = b"original"
        report.write_bytes(note)
        agent._skills["submit_results"].handler(text=note.decode(), files=[{"path": "generate/report.txt"}])
        return note.decode()

    monkeypatch.setattr(UmekoAgent, "chat", chat)
    settings = Settings(ModelConfig("fixture", "synthetic", "https://unused.invalid"),
                        database_url=test_database_url, replica_mode=True)
    objects = ObjectsFixture()
    monkeypatch.setenv("UMEKO_EXPERIMENTAL_OBS_REPLICAS", "true")
    from umeko.server import app as app_module

    class FixtureAdapter(ObsObjects):
        def __new__(cls, *args, **kwargs):
            return objects

    monkeypatch.setattr(app_module, "ObsObjects", FixtureAdapter)
    monkeypatch.setenv("UMEKO_SKILL_DIR", str(tmp_path / "skills-a"))
    first = create_app(settings, data_root=tmp_path / "data-a", workspace_root=tmp_path / "out-a")
    monkeypatch.setenv("UMEKO_SKILL_DIR", str(tmp_path / "skills-b"))
    second = create_app(settings, data_root=tmp_path / "data-b", workspace_root=tmp_path / "out-b")

    first.state.agent_service.agent_registry.save({
        "slug": "fixture", "name": "Fixture Agent", "description": "Fixture", "skill_names": [],
    })
    account = first.state.identity_store.create("fixture", sorted(SCOPES))
    with TestClient(first, base_url="http://127.0.0.1") as client:
        sent = client.post("/agent/fixture/v1/tasks", json={"prompt": "start"},
                           headers={"Authorization": "Bearer " + account["token"]})
        assert sent.status_code == 202, sent.text
        result = wait_task(client, sent.json()["id"], account["token"])
        assert result["status"] == "completed", result
        workspace = urlsplit(result["workspace_url"]).path
        landing = client.get(workspace)
        assert landing.status_code == 200, landing.text
        sid = client.get(workspace + "/v1/temporary").json()["session_id"]
        route = f"{workspace}/v1/sessions/{sid}/workspace"
        started = client.post(f"{workspace}/v1/sessions/{sid}/runs", json={"input": "hold"})
        assert started.status_code == 202, started.text
        try:
            assert draft_written.wait(10)
            with TestClient(second, base_url="http://127.0.0.1") as peer:
                assert peer.get(workspace).status_code == 200
                assert peer.get(workspace + "/v1/temporary").status_code == 200
                _assert_inflight_workspace_reads(client, peer, route)
                release_draft.set()
                events = client.get(workspace + "/v1/runs/" + started.json()["id"] + "/events")
                assert "run.completed" in events.text, events.text
                _assert_published_workspace_reads(client, peer, route)
        finally:
            release_draft.set()
    rmtree(tmp_path / "data-a")
    monkeypatch.setenv("UMEKO_SKILL_DIR", str(tmp_path / "skills-c"))
    replacement = create_app(settings, data_root=tmp_path / "data-c", workspace_root=tmp_path / "out-c")

    with TestClient(replacement, base_url="http://127.0.0.1") as client:
        landing = client.get(workspace)
        assert landing.status_code == 200, landing.text
        bootstrap = client.get(workspace + "/v1/temporary")
        assert bootstrap.status_code == 200, bootstrap.text
        sid = bootstrap.json()["session_id"]
        scope = workspace + "/v1/sessions/" + sid
        before = client.get(scope + "/workspace/files/content", params={"path": "generate/report.txt"})
        assert before.content == b"original"
        followup = client.post(scope + "/runs", json={"input": "continue"})
        assert followup.status_code == 202, followup.text
        events = client.get(workspace + "/v1/runs/" + followup.json()["id"] + "/events")
        assert "run.completed" in events.text, events.text
        after = client.get(scope + "/workspace/files/content", params={"path": "generate/report.txt"})
        assert after.content == b"continued"
        no_write = client.post(scope + "/workspace/entries", json={"type": "file", "path": "workspace/unsafe.txt"})
        assert no_write.status_code == 409, no_write.text


def test_obs_beta_is_opt_in_and_requires_replica_postgresql(monkeypatch):
    from umeko.host.obs_checkpoints import ObsObjects

    settings = SimpleNamespace(replica_mode=False, database_url=None)
    monkeypatch.delenv("UMEKO_EXPERIMENTAL_OBS_REPLICAS", raising=False)
    monkeypatch.setenv("UMEKO_OBS_ENDPOINT", "https://unused.invalid")
    assert ObsObjects.from_environment(settings) is None
    monkeypatch.setenv("UMEKO_EXPERIMENTAL_OBS_REPLICAS", "true")
    with pytest.raises(RuntimeError, match="requires"):
        ObsObjects.from_environment(settings)
    settings.replica_mode = True
    settings.database_url = "postgresql://unused.invalid/fixture"
    monkeypatch.delenv("UMEKO_OBS_BUCKET", raising=False)
    with pytest.raises(RuntimeError, match="configuration"):
        ObsObjects.from_environment(settings)
