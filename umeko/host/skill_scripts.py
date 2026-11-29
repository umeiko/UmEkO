"""PostgreSQL overlays for administrator-managed Python skill scripts."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
import time

from umeko.skill_layout import checked, member_path, slug
from umeko.skill_security import _files, _regular


@dataclass(frozen=True)
class ScriptRevision:
    body: bytes | None
    mtime: int

    def metadata(self, name):
        return {"name": name, "path": name, "size": len(self.body), "mtime": self.mtime}


class SkillScripts:
    """A committed row is authoritative; absent rows still use the shipped library."""

    def __init__(self, service):
        self.service = service
        self.enabled = service.store.backend == "postgresql"
        if self.enabled:
            with service.store.connect() as db:
                db.lock_schema()
                db.execute("""CREATE TABLE IF NOT EXISTS skill_script_versions (
                    pack TEXT NOT NULL, member TEXT NOT NULL, content BYTEA,
                    revision BIGINT NOT NULL, mtime BIGINT NOT NULL, PRIMARY KEY(pack,member)
                )""")

    @property
    def root(self):
        return self.service._skills_library_dir()

    def key(self, pack, member):
        pack = slug(pack)
        if not member.endswith(".py") or any(part.rstrip(" .") != part for part in member.split("/")):
            raise ValueError("脚本名须为 .py，且不能使用尾随空格或点")
        path = member_path(self.root, pack, member, create=True)
        return pack, path.relative_to(self.root.resolve() / pack).as_posix()

    def revisions(self, pack=None):
        if not self.enabled:
            return {}
        query = "SELECT pack,member,content,mtime FROM skill_script_versions"
        with self.service.store.connect() as db:
            if pack is None:
                rows = db.execute(query)
            else:
                rows = db.execute(query + " WHERE pack=?", (slug(pack),))
            return {(row["pack"], row["member"]): ScriptRevision(row["content"], row["mtime"]) for row in rows}

    def get_override(self, pack, member):
        pack, member = self.key(pack, member)
        with self.service.store.connect() as db:
            row = db.execute("SELECT content,mtime FROM skill_script_versions WHERE pack=? AND member=?",
                             (pack, member)).fetchone()
        return ScriptRevision(row["content"], row["mtime"]) if row else None

    def read(self, pack, member, *, revisions=None):
        target = member_path(self.root, pack, member)
        if self.enabled and member.endswith(".py"):
            key = self.key(pack, member)
            row = self.get_override(*key) if revisions is None else revisions.get(key)
            if row is not None:
                if row.body is None:
                    raise FileNotFoundError(member)
                return row.body
        if not target.is_file():
            raise FileNotFoundError(member)
        return _regular(target)

    def write(self, pack, member, body):
        pack, member = self.key(pack, member)
        with self.service.skill_approvals.lock, self.service.store.connect() as db:
            db.execute("""INSERT INTO skill_script_versions(pack,member,content,revision,mtime)
                          VALUES(?,?,?,1,?)
                          ON CONFLICT(pack,member) DO UPDATE SET content=excluded.content,
                          revision=skill_script_versions.revision+1, mtime=excluded.mtime""",
                       (pack, member, body, int(time.time())))
            # Transactional signal for consumers that maintain an external cache.
            # UmEkO itself reads PostgreSQL on demand, including after missed signals.
            db.execute("SELECT pg_notify('umeko_skill_scripts_changed', '')")

    def merge_metadata(self, pack, files, revisions):
        if not self.enabled:
            return files
        overlays = {member: revision for (name, member), revision in revisions.items() if name == pack}
        if not overlays:
            return files
        kept = []
        for entry in files:
            name = entry["name"]
            if name.endswith(".py"):
                try:
                    _, canonical = self.key(pack, name)
                except ValueError:
                    continue
                if canonical in overlays:
                    continue
            kept.append(entry)
        kept.extend(revision.metadata(name) for name, revision in overlays.items() if revision.body is not None)
        return sorted(kept, key=lambda entry: entry["name"])

    @contextmanager
    def library_snapshot(self, pack):
        """Private disk snapshot for existing tools that require a real directory."""
        pack = slug(pack)
        overlays = {name: revision for (_, name), revision in self.revisions(pack).items()}
        if not overlays:
            yield self.root
            return
        with TemporaryDirectory(prefix="umeko-skill-library-") as temp:
            root = Path(temp).resolve()
            package = checked(self.root, pack)
            for relative, path in _files(package) if package.is_dir() else ():
                if path.suffix in {".pyc", ".pyo"}:
                    continue
                output = member_path(root, pack, relative, create=True)
                if output.relative_to(root / pack).as_posix() not in overlays:
                    output.parent.mkdir(parents=True, exist_ok=True)
                    output.write_bytes(_regular(path))
            for relative, revision in overlays.items():
                if revision.body is not None:
                    output = member_path(root, pack, relative, create=True)
                    output.parent.mkdir(parents=True, exist_ok=True)
                    output.write_bytes(revision.body)
            yield root
