import sqlite3
from contextlib import contextmanager
from types import SimpleNamespace
import zipfile

import pytest

from umeko.host.obs_checkpoints import CheckpointConflict, CheckpointError, Checkpoints, pack, unpack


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
