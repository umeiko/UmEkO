"""宿主服务层（L2）：把 L1 运行时组装成可被各交付端复用的服务。

本包不 import 任何 Web 框架：
- server/（FastAPI，云场景）只做 HTTP/SSE 适配；
- 未来本地 IDE 入口可进程内直接使用，或本地 HTTP 复用同一服务。
"""

from __future__ import annotations

import hashlib
import json
import mimetypes
import shutil
import tempfile
import threading
import uuid
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from functools import partial, wraps
from pathlib import Path
from urllib.parse import quote

from umeko import events as ev
from umeko.agent import UmekoAgent
from umeko.cancellation import OperationCancelled
from umeko.archives import ARCHIVE_SUFFIXES, extract_archive, write_zip
from umeko.file_operations import bounded_path, operate_files
from umeko.config import ModelConfig, Settings
from umeko.prompts.system import DEFAULT_SYSTEM
from umeko.runner import Run, RunManager, TERMINAL_STATUSES
from umeko.session import Session
from umeko.tree import TreeNode, TreeBudget, build_tree, compile_filter
from umeko.host.profile import CLOUD_PROFILE, Profile
from umeko.host.browser_runtime import resolve_browser
from umeko.host.filebed import AdminFilebed
from umeko.skillpacks import parse_skill_pack_text, skill_packs_dir
from umeko.skill_layout import checked, copy_package, entry_path, entries, file_metadata, migrate_library, slug
from umeko.skill_security import ScriptTrust, guard_skill_write, protected_name
from umeko.images import IMAGE_EXTS, detect_image_format, validate_image
from umeko.host.skill_approvals import SkillApprovals, skill_maintenance
from umeko.host.skill_scripts import SkillScripts
from umeko.host.storage import Store
from umeko.host.obs_checkpoints import CheckpointError, Checkpoints, SessionWorkspace
from umeko.host.results import MACHINE_RESULTS_PROMPT, SUBMISSION_REMINDER, ResultSubmission
from umeko.host.replicas import ReplicaLeaseLost, ReplicaRunManager, ReplicaRuntime
from umeko.host.configuration import deployment_defaults, model_from_row, resolve_provider_settings


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def coordinated_session(method):
    @wraps(method)
    def locked(self, session_id, *args, **kwargs):
        with self.session_guard(session_id):
            return method(self, session_id, *args, **kwargs)
    return locked


class SessionWorkspaceBusy(RuntimeError):
    """The shared workspace is owned by an active run."""


def coordinated_workspace_write(method):
    @wraps(method)
    def locked(self, session_id, *args, **kwargs):
        with self.session_guard(session_id):
            if self.replicas and self.active_run(session_id):
                raise SessionWorkspaceBusy("Session 正在运行，暂时不能修改文件")
            if self.checkpoints is not None and method.__name__ not in {"save_file", "attach_workspace_file"}:
                raise SessionWorkspaceBusy("OBS beta 暂不支持此工作区编辑操作；附件上传和运行时写入仍可用")
            return method(self, session_id, *args, **kwargs)
    return locked


def _artifact_kind(path: Path) -> str:
    if path.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}:
        return "image"
    if path.suffix.lower() == ".svg":
        return "svg"
    if path.suffix.lower() in {".log", ".txt", ".md", ".csv", ".json", ".xml", ".html"}:
        return "text"
    return "file"


@dataclass
class SessionState:
    id: str
    created_at: str
    root: Path
    session: Session
    agent: UmekoAgent
    user_id: str = ""
    title: str = "未命名会话"
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    files: dict[str, Path] = field(default_factory=dict)
    active_run_holder: dict = field(default_factory=lambda: {"run": None}, repr=False)
    mounted_resources: dict[str, set[str]] = field(
        default_factory=lambda: {"skills": set()}, repr=False
    )
    builtin_resources: dict[str, set[str]] = field(
        default_factory=lambda: {"skills": set()}, repr=False
    )
    agent_snapshot: dict | None = field(default=None, repr=False)
    result_submission: ResultSubmission | None = field(default=None, repr=False)
    tool_access: frozenset[str] = field(default_factory=frozenset, repr=False)


class AgentService:
    """宿主服务（L2）：Session 装配、运行调度、工作区与 Skill 资源。

    纯 Python 实现，不依赖任何 Web 框架；FastAPI（云）/ 本地 IDE / CLI
    各自作为薄适配层复用它。Session 与运行态在内存，历史与挂载在共享数据库。
    """

    WORKSPACE_ROOTS = ("workspace", "attachments", "generate")

    def __init__(
        self,
        settings: Settings,
        data_root: str | Path,
        workspace_root: str | Path = "output",
        store: Store | None = None,
        profile: Profile = CLOUD_PROFILE,
        command_runner=None,
        *,
        object_store=None,
        admin_filebed: AdminFilebed | None = None,
    ):
        self._base_settings = deployment_defaults(settings)
        self.admin_filebed = (admin_filebed or AdminFilebed.from_environment()).separate_from(object_store)
        self.profile = profile
        # run_command 工具后端（CommandRunner 协议）；云场景必须保持 None
        self._command_runner = command_runner if profile.allow_command else None
        self.data_root = Path(data_root).resolve()
        self.data_root.mkdir(parents=True, exist_ok=True)
        self.workspace_root = Path(workspace_root).resolve()
        self.workspace_root.mkdir(parents=True, exist_ok=True)
        self.store = store or Store.from_settings(settings, self.data_root)
        self.replicas = None
        self.checkpoints = self.session_workspace_storage = None
        self._workspace_revisions = {}
        self._workspace_read_slots = threading.BoundedSemaphore(4)
        if object_store is not None and not settings.replica_mode:
            raise ValueError("OBS workspaces require PostgreSQL replica mode")
        if settings.replica_mode:
            self._replica_skill_root = skill_packs_dir().resolve()
            self.replicas = ReplicaRuntime(
                self.store, self.data_root, self._replica_skill_root,
                data_volume_id=settings.replica_data_volume_id, skills_volume_id=settings.replica_skills_volume_id,
                object_store=object_store,
            )
            self._base_settings = self.replicas.settings(self._base_settings)
            if object_store is not None:
                self.checkpoints = Checkpoints(self.replicas, object_store)
                self.session_workspace_storage = SessionWorkspace(self.checkpoints)
        self.settings = resolve_provider_settings(self._base_settings, self.store)
        self.sessions: dict[str, SessionState] = {}
        self._lock = threading.Lock()
        self.run_manager = ReplicaRunManager(self.replicas) if self.replicas else RunManager(max_workers=4)
        self.skill_approvals = SkillApprovals(self)
        self.skill_scripts = SkillScripts(self)

    @property
    def runs(self) -> dict[str, Run]:
        """兼容入口：Run 注册表由 RunManager 持有。"""
        return self.run_manager.runs

    # ---------- Workspace 文件树 ----------

    def session_workspace(self, session_id: str) -> Path:
        root = self.get_session(session_id).root / "workspace"
        root.mkdir(parents=True, exist_ok=True)
        return root

    def _workspace_roots(self, session_id: str, *, allow_skills: bool = False) -> tuple[Path, ...]:
        session = self.get_session(session_id)
        return self._workspace_roots_at(session.root, allow_skills, session.session.allowed_skill_packs)

    def _workspace_roots_at(self, root, allow_skills, allowed_skill_packs):
        roots = tuple(root / name for name in self.WORKSPACE_ROOTS)
        if not allow_skills:
            return roots
        directory = root / "client/skills"
        return roots + tuple(directory / name for name in entries(directory)
                             if allowed_skill_packs is None or name in allowed_skill_packs)

    def _workspace_path(
        self, session_id: str, relative_path: str, *, must_exist: bool = True,
        allow_root: bool = True, allow_skills: bool = False,
    ) -> Path:
        session = self.get_session(session_id)
        roots = self._workspace_roots_at(session.root, allow_skills, session.session.allowed_skill_packs)
        return self._workspace_path_at(session.root, roots, relative_path, must_exist, allow_root)

    @staticmethod
    def _workspace_path_at(root, roots, relative_path, must_exist=True, allow_root=True):
        candidate = bounded_path(root, relative_path, roots, allow_root=allow_root)
        relative = candidate.relative_to(root)
        if not allow_root and relative.parts[:2] == ("client", "skills") and relative.parts[3:] == ("SKILL.md",):
            raise ValueError("技能入口请通过技能编辑器保存，不能移动、替换或删除")
        if must_exist and not candidate.exists():
            raise FileNotFoundError(relative_path)
        return candidate

    @contextmanager
    def _workspace_read(self, session_id, allow_skills=False):
        if self.checkpoints is None:
            session = self.get_session(session_id)
            yield session.root, self._workspace_roots_at(
                session.root, allow_skills, session.session.allowed_skill_packs)
            return

        record = self.store.session_by_id(session_id)
        if record is None:
            raise KeyError("Session 不存在")
        snapshot = self._task_session_snapshot(session_id, record)
        allowed = {Path(item["name"]).stem for item in snapshot["dispatched_skills"]} if snapshot else None
        revision = self.checkpoints.current(session_id)
        if revision is None or not self._workspace_read_slots.acquire(blocking=False):
            raise CheckpointError("Committed workspace unavailable")
        try:
            with tempfile.TemporaryDirectory(prefix="umeko-workspace-reader-") as directory:
                root = Path(directory).resolve() / "snapshot"
                self.checkpoints.restore(session_id, revision, root)
                yield root, self._workspace_roots_at(root, allow_skills, allowed)
        finally:
            self._workspace_read_slots.release()

    def workspace_tree(self, session_id: str, name_filter: str = "") -> list[dict]:
        pattern = name_filter or None
        compile_filter(pattern)
        budget = TreeBudget()
        nodes: list[dict] = []
        with self._workspace_read(session_id) as (_, roots):
            for directory in roots:
                if directory.is_dir():
                    tree = build_tree(directory, budget=budget, pattern=pattern)
                    tree.path = directory.name
                    nodes.append(self._tree_node_to_dict(tree))
        return nodes

    @contextmanager
    def workspace_preview(self, session_id, relative_path, *, allow_skills=False):
        with self._workspace_read(session_id, allow_skills) as (root, roots):
            path = self._workspace_path_at(root, roots, relative_path)
            if not path.is_file():
                raise FileNotFoundError(relative_path)
            yield path

    @contextmanager
    def workspace_download_read(self, session_id, relative_path, *, allow_skills=False):
        with self._workspace_read(session_id, allow_skills) as (root, roots):
            path = self._workspace_path_at(root, roots, relative_path)
            target, temporary = self._workspace_archive(path, relative_path)
            try:
                yield target, temporary
            finally:
                if temporary:
                    target.unlink(missing_ok=True)

    @staticmethod
    def _tree_node_to_dict(node: TreeNode) -> dict:
        base = {
            "name": node.name,
            "path": node.path,
            "type": "directory" if node.is_dir else "file",
            "children": [AgentService._tree_node_to_dict(c) for c in node.children],
        }
        if not node.is_dir:
            base["size"] = node.size
        if node.omitted or node.children_truncated:
            base["truncated"] = True
            omitted = node.omitted
            hint = f"其余 {omitted} 项" if omitted else "部分内容"
            base["children"].append({
                "name": f"…（{hint}被折叠）",
                "path": f"{node.path}/__truncated__",
                "type": "file",
                "size": None,
                "children": [],
                "virtual": True,
            })
        return base

    def workspace_file(self, session_id: str, relative_path: str, *, allow_skills: bool = False) -> Path:
        candidate = self._workspace_path(session_id, relative_path, allow_skills=allow_skills)
        if not candidate.is_file():
            raise FileNotFoundError(relative_path)
        return candidate

    def workspace_download(self, session_id: str, relative_path: str, *, allow_skills: bool = False) -> tuple[Path, bool]:
        """返回下载目标；目录会打包为临时 ZIP，并由响应层负责删除。"""
        target = self._workspace_path(session_id, relative_path, allow_skills=allow_skills)
        return self._workspace_archive(target, relative_path)

    @staticmethod
    def _workspace_archive(target, relative_path):
        if target.is_file():
            return target, False
        if not target.is_dir():
            raise FileNotFoundError(relative_path)

        handle = tempfile.NamedTemporaryFile(
            prefix="umeko-directory-", suffix=".zip", delete=False
        )
        archive = Path(handle.name)
        handle.close()
        archive.unlink()
        try:
            write_zip(target, archive)
            return archive, True
        except Exception:
            archive.unlink(missing_ok=True)
            raise

    def web_value(self, session_id: str, value):
        if isinstance(value, str):
            value = self.web_text(session_id, value)
        elif isinstance(value, list):
            value = [self.web_value(session_id, item) for item in value]
        elif isinstance(value, dict):
            value = {key: self.web_value(session_id, item) for key, item in value.items()}
        return value

    def web_text(self, session_id: str, content: str | None) -> str | None:
        """隐藏服务器路径，同时保留可点击的 Session 文件引用。

        本地场景（profile.mask_paths=False）路径本来就在用户自己机器上，
        直接原样返回，方便 IDE 展示与跳转。
        """
        if not content or not self.profile.mask_paths:
            return content
        session = self.sessions.get(session_id) or self.get_session(session_id)
        session_root = str(session.root.resolve())
        root_variants = {session_root, session_root.replace("\\", "/")}
        if not any(source in content for source in root_variants):
            return content
        replacements: list[tuple[str, str]] = []
        for root_name in self.WORKSPACE_ROOTS:
            root = session.root / root_name
            if not root.exists():
                continue
            for path in (root, *root.rglob("*")):
                try:
                    relative = path.resolve().relative_to(session.root).as_posix()
                except (OSError, ValueError):
                    continue
                if path.is_file():
                    replacement = f"[{relative}](workspace-file:{quote(relative, safe='')})"
                elif path.is_dir():
                    replacement = f"`{relative}`"
                else:
                    continue
                resolved = str(path.resolve())
                replacements.extend(
                    (
                        (resolved, replacement),
                        (resolved.replace("\\", "/"), replacement),
                    )
                )

        rendered = content
        for source, replacement in sorted(set(replacements), key=lambda item: len(item[0]), reverse=True):
            rendered = rendered.replace(source, replacement)

        for source in root_variants:
            rendered = rendered.replace(source, "当前 Session")
        return rendered

    @coordinated_workspace_write
    def create_workspace_entry(self, session_id: str, relative_path: str, entry_type: str, *, allow_skills: bool = False) -> Path:
        target = self._workspace_path(session_id, relative_path, must_exist=False, allow_root=False, allow_skills=allow_skills)
        guard_skill_write(target)
        if target.exists():
            raise ValueError(f"已存在：{relative_path}")
        if not target.parent.is_dir():
            raise ValueError("父目录不存在")
        if entry_type == "directory":
            target.mkdir()
        elif entry_type == "file":
            target.touch()
        else:
            raise ValueError("不支持的文件类型")
        return target

    @coordinated_workspace_write
    def transfer_workspace_entry(
        self, session_id: str, source_path: str, target_path: str, operation: str, *, allow_skills: bool = False
    ) -> Path:
        if operation not in {"copy", "move"}:
            raise ValueError("不支持的文件操作")
        return self.operate_session_files("cp" if operation == "copy" else "mv",
                                          session_id=session_id, path=source_path,
                                          target=target_path, recursive=True, allow_skills=allow_skills)

    @coordinated_workspace_write
    def delete_workspace_entry(self, session_id: str, relative_path: str, *, allow_skills: bool = False) -> None:
        self.operate_session_files("rm", relative_path, session_id=session_id, recursive=True, allow_skills=allow_skills)

    def operate_session_files(self, operation: str, path: str, target: str = "", *,
                              session_id: str, recursive: bool = False, overwrite: bool = False,
                              should_cancel=None, allow_skills: bool = False) -> Path:
        session = self.get_session(session_id)
        allowed = self._workspace_roots(session_id, allow_skills=allow_skills)
        if allow_skills:
            self._workspace_path(session_id, path, allow_root=operation == "cp", allow_skills=True)
            if target:
                self._workspace_path(session_id, target, must_exist=False, allow_root=False, allow_skills=True)
        source = bounded_path(session.root, path, allowed)
        if self.checkpoints is not None and operation in {"mv", "rm"}:
            if any(item.is_relative_to(source) for item in session.files.values()):
                raise ValueError("OBS beta 暂不支持移动或删除已登记的附件")
        result = operate_files(operation, path, target, root=session.root, allowed_roots=allowed,
                               recursive=recursive, overwrite=overwrite, should_cancel=should_cancel)
        if operation in {"mv", "rm"}:
            destination = result if operation == "mv" else None
            self.store.rewrite_session_file_paths(session_id, source, destination)
            for file_id, registered in list(session.files.items()):
                try:
                    tail = registered.relative_to(source)
                except ValueError:
                    continue
                if destination is None:
                    session.files.pop(file_id, None)
                else:
                    session.files[file_id] = destination / tail
        return result

    @coordinated_workspace_write
    def save_workspace_file(
        self, session_id: str, filename: str, content: bytes,
        relative_dir: str = "", *, allow_skills: bool = False,
    ) -> Path:
        clean_name = Path(filename).name.strip()
        if not clean_name:
            raise ValueError("文件名不能为空")
        # Uploads may target any workspace root or its subdirectories. This
        # writes a child file, unlike moving/deleting the protected root itself.
        workspace = self.session_workspace(session_id)
        if relative_dir:
            target_dir = self._workspace_path(
                session_id, relative_dir, must_exist=True, allow_root=True, allow_skills=allow_skills
            )
            if not target_dir.is_dir():
                raise ValueError(f"目标目录不存在：{relative_dir}")
        else:
            target_dir = workspace
        session = self.get_session(session_id)
        if target_dir.relative_to(session.root).parts[:2] == ("client", "skills") and session.lock.locked():
            raise ValueError("会话正在执行 Run，暂时不能修改技能文件")
        stem = Path(clean_name).stem
        suffix = Path(clean_name).suffix
        path = target_dir / clean_name
        guard_skill_write(path)
        counter = 1
        while path.exists():
            path = target_dir / f"{stem}_{counter}{suffix}"
            counter += 1
        self._workspace_path(session_id, path.relative_to(self.get_session(session_id).root).as_posix(),
                             must_exist=False, allow_root=False, allow_skills=allow_skills)
        guard_skill_write(path)
        path.write_bytes(content)
        return path

    # ---------- 跨平台压缩包解压 ----------

    ARCHIVE_SUFFIXES = ARCHIVE_SUFFIXES

    @coordinated_workspace_write
    def extract_archive(self, session_id: str, relative_path: str, *, allow_skills: bool = False) -> Path:
        session = self.get_session(session_id)
        archive = bounded_path(session.root, relative_path,
                               self._workspace_roots(session_id, allow_skills=allow_skills))
        if not archive.is_file():
            raise FileNotFoundError(relative_path)
        return extract_archive(archive)

    # ---------- Session 生命周期 ----------

    def _skills_library_dir(self) -> Path:
        """服务器技能库目录（与 run_skill_script / 管理面同源）。"""
        return self._replica_skill_root if self.replicas else skill_packs_dir()

    @skill_maintenance
    def dispatch_skill(self, target, trust, name, content):
        pack = slug(name)
        if (entry_path(target, pack, create=True).exists()
                and checked(target, "." + pack + ".dispatched").exists()
                and checked(trust.records, pack + ".json").exists()):
            return
        with self.skill_scripts.library_snapshot(pack) as source:
            copy_package(source, target, pack, content)
            trust.issue(pack, source, approved_files=self.skill_approvals.approved_files(pack))

    def session_guard(self, session_id):
        return self.replicas.lock("session", session_id) if self.replicas and session_id else nullcontext()

    @skill_maintenance
    def create_session(
        self,
        *,
        user_id="",
        title="未命名会话",
        _restore_id=None,
        settings: Settings | None = None,
        agent_snapshot: dict | None = None,
        machine_results: bool = False,
    ) -> SessionState:
        effective = settings if settings is not None else self.effective_settings_for(user_id, _restore_id)
        effective = self._agent_vision_settings(effective, agent_snapshot, user_id)
        session_id = _restore_id or f"sess_{uuid.uuid4().hex}"
        root = self.data_root / "users" / user_id / "sessions" / session_id
        private_trust = self.data_root / "skill_trust" / session_id
        restored_revision = None
        if self.checkpoints is not None and _restore_id:
            restored_revision = self.checkpoints.current(session_id)
            if restored_revision is None:
                raise CheckpointError("Session has no committed workspace")
            if (self._workspace_revisions.get(session_id) != restored_revision
                    or not root.is_dir() or not private_trust.is_dir()):
                self.session_workspace_storage.recover(session_id, restored_revision, root, private_trust)
                self._workspace_revisions[session_id] = restored_revision
        root.mkdir(parents=True, exist_ok=bool(_restore_id))
        (root / "workspace").mkdir(exist_ok=True)
        (root / "attachments").mkdir(exist_ok=True)
        (root / "generate").mkdir(exist_ok=True)
        builtin_resources = {"skills": set()}
        target = root / "client" / "skills"
        target.mkdir(parents=True, exist_ok=True)
        migrate_library(target)
        script_trust = ScriptTrust(target, private_trust,
                                   revocation_check=self.skill_approvals.check_revocations)
        # Skill 分发唯一通道：管理员在管理面「默认 Skill」维护（default_skills 表）。
        # 文件系统 skills/ 目录不再自动播种——是否下发由管理员决定；停用项不下发。
        dispatched = agent_snapshot["dispatched_skills"] if agent_snapshot else self.store.default_skills(enabled_only=True)
        for item in dispatched:
            if restored_revision is None:
                self.dispatch_skill(target, script_trust, item["name"], item["content"])
            if parse_skill_pack_text(item["content"]) is not None:
                builtin_resources["skills"].add(item["name"])
            # Dispatch complete, independent packages; subsequent reads/execution
            # use this session copy and never mutate the shared library.

        session = Session(
            effective,
            root / "generate",
            skill_dir=root / "client" / "skills",
            allowed_skill_packs={Path(item["name"]).stem for item in dispatched} if agent_snapshot else None,
        )
        session.script_trust = script_trust
        if agent_snapshot is None:
            session.catalog_skill_names = set()
        holder: dict[str, Run | None] = {"run": None}

        tool_event_ids = {"main": [], "subagent": []}  # started→completed 关联队列

        def on_event(event_type: str, data: dict) -> None:
            """引擎事件（L1）-> 宿主事件（L2），Web 前端 SSE 契约保持不变。"""
            run = holder["run"]
            if run is None:
                return
            if event_type == ev.ASSISTANT_DELTA:
                text = data.get("text", "")
                run.emit("assistant.delta", text=text)
                run.emit("usage.delta", chars=len(text), kind="assistant")
            elif event_type == ev.REASONING_DELTA:
                text = data.get("text", "")
                run.emit("reasoning.status", status="thinking")
                run.emit("reasoning.delta", text=text)
                run.emit("usage.delta", chars=len(text), kind="reasoning")
            elif event_type == ev.TOOL_TICK:
                run.emit("usage.delta", chars=len(data.get("text", "")), kind="tool")
            elif event_type == ev.MODEL_STATUS:
                run.emit(ev.MODEL_STATUS, phase=data["phase"])
            elif event_type == ev.TOOL_STARTED:
                run.emit("tool.started", name=data.get("name"),
                         arguments=data.get("arguments"))
                try:
                    db_id = self.store.add_tool_event(
                        session_id, agent="main", name=data.get("name", "tool"),
                        arguments=json.dumps(data.get("arguments"), ensure_ascii=False)
                        if data.get("arguments") is not None else None,
                        run_id=run.id,
                    )
                    tool_event_ids["main"].append(db_id)
                except Exception:
                    pass  # 持久化失败不阻断运行
            elif event_type == ev.TOOL_COMPLETED:
                name = data.get("name", "tool")
                run.emit("tool.completed", name=name, result=data.get("result"))
                run.emit("workspace.changed", reason=f"tool:{name}")
                pending = tool_event_ids["main"]
                if pending:
                    db_id = pending.pop(0)
                    try:
                        self.store.complete_tool_event(
                            db_id,
                            json.dumps(data.get("result"), ensure_ascii=False)
                            if data.get("result") is not None else None,
                        )
                    except Exception:
                        pass
            elif event_type == ev.TOOL_PROGRESS:
                run.emit("tool.progress", name=data.get("name"),
                         output_delta=data.get("output_delta", ""))
            elif event_type == ev.PROGRESS_UPDATED:
                run.emit("progress.updated", message=data.get("message"))
                run.emit("workspace.changed", reason="progress")
            elif event_type.startswith(ev.SUBAGENT_PREFIX):
                run.emit(event_type, **data)
                sub = event_type[len(ev.SUBAGENT_PREFIX):]
                if sub == "usage":
                    run.emit("usage.delta", chars=data.get("chars", 0), kind="subagent")
                if sub == "tool.started":
                    try:
                        db_id = self.store.add_tool_event(
                            session_id, agent="subagent", name=data.get("name", "tool"),
                            arguments=json.dumps(data.get("arguments"), ensure_ascii=False)
                            if data.get("arguments") is not None else None,
                            run_id=run.id,
                        )
                        tool_event_ids["subagent"].append(db_id)
                    except Exception:
                        pass
                if sub == "tool.completed":
                    run.emit("workspace.changed",
                             reason=f"subagent:{data.get('name', 'tool')}")
                    pending = tool_event_ids["subagent"]
                    if pending:
                        db_id = pending.pop(0)
                        try:
                            self.store.complete_tool_event(
                                db_id,
                                json.dumps(data.get("result"), ensure_ascii=False)
                                if data.get("result") is not None else None,
                            )
                        except Exception:
                            pass

        restored = self.store.session_by_id(_restore_id) if _restore_id else None
        machine_results = machine_results or bool(restored and restored.get("purpose") == "task")
        system_prompt = DEFAULT_SYSTEM + ("\n\n当前智能体工作指引：\n" + agent_snapshot["system_prompt"] if agent_snapshot and agent_snapshot.get("system_prompt") else "")
        if machine_results:
            system_prompt += MACHINE_RESULTS_PROMPT
        submission = ResultSubmission(root) if machine_results else None
        tool_access = self.store.effective_tool_names(user_id)
        browser_executable = None
        if effective.browser_obs_key or effective.browser_executable_path:
            browser_executable = partial(resolve_browser, effective, self.data_root, filebed=self.admin_filebed)
        agent = UmekoAgent(
            effective,
            session,
            system_prompt,
            extra_skills=(submission.tool(),) if submission else (),
            output_root=root,
            readable_root=root,
            readable_roots=(*tuple(root / name for name in self.WORKSPACE_ROOTS), target),
            command_runner=self._command_runner,
            file_operator=lambda operation, path, target="", **kwargs: self.operate_session_files(
                operation, path, target, session_id=session_id, **kwargs
            ),
            should_cancel=lambda: bool(
                holder["run"] and holder["run"].cancel_requested()
            ),
            on_event=on_event,
            allowed_tools=tool_access,
            tool_authorizer=lambda name: name in self.store.effective_tool_names(user_id),
            browser_executable=browser_executable,
        )
        state = SessionState(
            session_id, _now(), root, session, agent, user_id=user_id, title=title,
            active_run_holder=holder, builtin_resources=builtin_resources,
            agent_snapshot=agent_snapshot,
            result_submission=submission,
            tool_access=tool_access,
        )
        with self._lock:
            self.sessions[session_id] = state
        if _restore_id:
            state.mounted_resources = self.store.resource_mounts(session_id)
            self._sync_mounted_resources(state)
            summary, messages = self.store.context_messages(session_id)
            agent.restore_history(messages, summary)
            # 恢复附件映射：上次会话上传的 file_id → 磁盘文件（失效路径自动剔除）
            state.files.update(self._attachment_files(state))
        else:
            self.store.save_session(session_id, user_id, title)
            if self.checkpoints is not None:
                try:
                    self._publish_workspace(state)
                except Exception:
                    self.evict_session(session_id)
                    raise
        if agent_snapshot is not None:
            # An agent delivery fixes its disclosed skills; mirror that selection in the UI.
            for name in builtin_resources["skills"]:
                if name not in state.mounted_resources["skills"]:
                    state.mounted_resources["skills"].add(name)
                    self.store.set_resource_mount(session_id, "skills", name, True)
        return state

    def _attachment_files(self, session):
        workspace = session.root if self.checkpoints is not None else None
        return self.store.session_files(session.id, workspace_root=workspace)

    def _publish_workspace(self, session, metadata=None):
        expected = self._workspace_revisions.get(session.id)
        try:
            prepared = self.session_workspace_storage.prepare(
                session.id, expected, session.root, session.session.script_trust.records,
            )
            with self.store.connect() as db:
                revision = self.checkpoints.commit(session.id, expected, prepared, connection=db)
                if metadata is not None:
                    metadata(db)
            self._workspace_revisions[session.id] = revision
        except Exception:
            # The next get_session must discard the modified execution copy.
            self._workspace_revisions.pop(session.id, None)
            raise

    def get_session(self, session_id: str) -> SessionState:
        if self.checkpoints is None:
            return self._get_session(session_id)
        with self.session_guard(session_id):
            cached = self.sessions.get(session_id)
            if cached is not None and not cached.active_run_holder["run"]:
                pointer = self.checkpoints.current(session_id)
                if pointer is None or pointer != self._workspace_revisions.get(session_id):
                    self.evict_session(session_id)
            return self._get_session(session_id)

    def _get_session(self, session_id: str) -> SessionState:
        try:
            session = self.sessions[session_id]
            if self.replicas:
                record = self.store.session_by_id(session_id)
                if record is None:
                    self.evict_session(session_id)
                    raise KeyError(session_id)
                session.files = self._attachment_files(session)
            return session
        except KeyError as exc:
            record = self.store.session_by_id(session_id)
            if record is None:
                raise KeyError(f"未知会话：{session_id}") from exc
            return self.create_session(
                user_id=record["user_id"], title=record["title"],
                _restore_id=session_id, agent_snapshot=self._task_session_snapshot(session_id, record),
            )

    def _task_session_snapshot(self, session_id, record):
        if record.get("purpose") != "task":
            return None
        with self.store.connect() as db:
            task = db.execute(
                "SELECT input_json,workspace_evicted_at,workspace_expires_at,status "
                "FROM service_tasks WHERE session_id=?", (session_id,),
            ).fetchone()
        if not task:
            return None
        expired = (task["status"] in TERMINAL_STATUSES and task["workspace_expires_at"]
                   and task["workspace_expires_at"] <= _now())
        if task["workspace_evicted_at"] or expired:
            raise KeyError("该节点已过期，请重新申请")
        return json.loads(task["input_json"]).get("agent_snapshot")

    # ---------- Run 执行 ----------

    @coordinated_session
    def create_run(self, session_id: str, user_input: str, attachments: list[str]) -> Run:
        if self.active_run(session_id) is not None:
            raise ValueError("当前 Session 已有任务正在运行")
        if self.replicas:
            self.evict_session(session_id)
        session = self.get_session(session_id)
        # 用户级/会话级模型选择在每个新 Run 生效：配置有变化就重装配该 Session
        # （DB 历史保留，重建后自动恢复上下文，不影响其他在线 Session）。
        session = self._session_with_current_models(session)
        if session.title == "未命名会话":
            title = " ".join(user_input.strip().split())[:28] or "未命名会话"
            session.title = title
            self.store.rename_session(session_id, session.user_id, title)
        paths: list[Path] = []
        for file_id in attachments:
            if file_id not in session.files:
                raise ValueError(f"未知附件：{file_id}")
            paths.append(session.files[file_id])
        run = self.run_manager.create(session_id)
        try:
            self.store.add_message(session_id, "user", user_input,
                                   json.dumps([path.name for path in paths], ensure_ascii=False))
            session.active_run_holder["run"] = run
            self.run_manager.submit(run, lambda: self._execute_run(session, run, user_input, paths))
        except Exception:
            run.finish("failed", error="无法启动本轮会话")
            session.active_run_holder["run"] = None
            raise
        return run

    def _session_with_current_models(self, session: SessionState) -> SessionState:
        """Refresh authorization before any new model work, including manual compaction."""
        effective = self._agent_vision_settings(
            self.effective_settings_for(session.user_id, session.id), session.agent_snapshot, session.user_id)
        if self.store.is_human_user(session.user_id) and effective.text_model.model_id is None:
            access = self.store.user_model_access(session.user_id)
            if (self._base_settings.registry_managed or self.store.list_providers()
                    or any(value is not None for value in access.values())):
                raise ValueError("当前没有对你开放的模型，请联系管理员设置模型权限")
        if effective != session.agent.settings or self.store.effective_tool_names(session.user_id) != session.tool_access:
            record = self.store.session_by_id(session.id)
            self.evict_session(session.id)
            session = self.create_session(user_id=record["user_id"], title=record["title"],
                _restore_id=session.id, settings=effective, agent_snapshot=session.agent_snapshot)
        return session

    def _execute_run(
        self, session: SessionState, run: Run, user_input: str, paths: list[Path]
    ) -> None:
        with session.lock:
            if run.cancel_requested():
                self._finish_cancelled(session, run)
                if hasattr(self, "task_service"):
                    self.task_service.workspace_finished(session, run)
                return
            run.start()
            if session.result_submission:
                session.result_submission.begin_run(run.id)
            try:
                images = [validate_image(path) for path in paths
                          if detect_image_format(path) is not None or path.suffix.lower() in IMAGE_EXTS]
                documents = [path for path in paths if path not in images]
                prompt = user_input
                session.mounted_resources = self.store.resource_mounts(session.id)
                self._sync_mounted_resources(session)
                if documents:
                    prompt += (
                        "\n\n[系统提供的本轮用户附件]\n"
                        + "\n".join(f"- {path.name}: {path}" for path in documents)
                        + "\n在回答本轮问题前，必须先用 read_document 读取上述附件；"
                        "不要只根据文件名或用户描述猜测内容。"
                    )
                reply = session.agent.chat(prompt, images=images or None)
                if (session.result_submission and session.result_submission.result is None
                        and not run.cancel_requested()):
                    # One bounded repair turn for a model that answered without calling the tool.
                    reply = session.agent.chat(SUBMISSION_REMINDER)
                if session.result_submission and not run.cancel_requested():
                    run.structured_result = session.result_submission.for_run(run.id)
                    reply = run.structured_result["text"]
                if self.checkpoints is not None and not run.cancel_requested():
                    with self.session_guard(session.id):
                        self._publish_workspace(session, lambda db: self.store.add_message(
                            session.id, "assistant", reply, connection=db))
                else:
                    if self.checkpoints is not None:
                        self._workspace_revisions.pop(session.id, None)
                    self._save_run_reply(session.id, reply)
                if run.cancel_requested():
                    run.finish("cancelled", reply=reply)
                else:
                    run.finish("completed", reply=reply)
            except ReplicaLeaseLost:
                self._workspace_revisions.pop(session.id, None)
                return
            except OperationCancelled:
                self._workspace_revisions.pop(session.id, None)
                self._finish_cancelled(session, run)
            except Exception as exc:
                self._workspace_revisions.pop(session.id, None)
                run.finish("failed", error=str(exc))
            finally:
                if session.active_run_holder["run"] is run:
                    session.active_run_holder["run"] = None
                if hasattr(self, "task_service"):
                    try:
                        self.task_service.workspace_finished(session, run)
                    except Exception:
                        import logging
                        logging.getLogger(__name__).exception("Failed to retain temporary workspace metadata")

    def _save_run_reply(self, session_id, reply):
        if self.replicas:
            with self.store.connect() as db:
                self.replicas.require_owner(db)
                self.store.add_message(session_id, "assistant", reply, connection=db)
        else:
            self.store.add_message(session_id, "assistant", reply)

    def _finish_cancelled(self, session: SessionState, run: Run) -> None:
        reply = "任务已停止。"
        self._save_run_reply(session.id, reply)
        run.finish("cancelled", reply=reply)
        if session.active_run_holder["run"] is run:
            session.active_run_holder["run"] = None

    def active_run(self, session_id: str) -> Run | None:
        if self.replicas:
            return self.run_manager.active(session_id)
        run = self.get_session(session_id).active_run_holder["run"]
        if run is None or run.status in {"completed", "failed", "cancelled"}:
            return None
        return run

    def context_stats(self, session_id: str) -> dict:
        session = self.get_session(session_id)
        local = session.active_run_holder["run"]
        if self.replicas and (local is None or local.finished):
            return session.agent.context_stats(restored_context=self.store.context_messages(session_id))
        return session.agent.context_stats()

    @coordinated_session
    def compact_context(self, session_id: str) -> dict:
        if self.active_run(session_id) is not None:
            raise ValueError("任务运行中，暂时不能压缩上下文")
        if self.replicas:
            self.evict_session(session_id)
        session = self.get_session(session_id)
        session = self._session_with_current_models(session)
        with session.lock:
            result = session.agent.compact_context()
            if not result.get("compressed"):
                return result
            response = dict(result)
            summary = response.pop("summary")
            retained = response.pop("retained_plain_messages")
            self.store.save_context_summary(session_id, summary, retained)
            return response

    @coordinated_session
    def clear_context(self, session_id: str) -> dict:
        if self.active_run(session_id) is not None:
            raise ValueError("任务运行中，暂时不能清空上下文")
        session = self.get_session(session_id)
        with session.lock:
            result = session.agent.clear_context()
            self.store.clear_context(session_id)
            return result

    @coordinated_session
    def clear_chat(self, session_id: str) -> int:
        """清空聊天记录与上下文（保留文件与 Skill 挂载，相当于干净重来）。"""
        if self.active_run(session_id) is not None:
            raise ValueError("任务运行中，暂时不能清空聊天")
        session = self.get_session(session_id)
        with session.lock:
            session.agent.clear_context()
            return self.store.clear_chat(session_id)

    def cancel_run(self, run_id: str) -> Run:
        run = self.get_run(run_id)
        run.request_cancel()
        return run

    # ---------- Session 复制 ----------

    @coordinated_session
    def clone_session(self, session_id: str, user_id: str) -> SessionState:
        """复制会话：目录树（workspace/attachments/generate/client）+ 对话记录 + 上下文摘要。

        复制的是"当前上下文可见"的内容（与清空/压缩语义一致：context_cutoff 之前的
        消息不复制，summary 保留）。原会话保持不动。
        """
        source = self.get_session(session_id)  # 不存在会抛 KeyError
        if source.user_id != user_id:
            raise KeyError(session_id)
        if self.active_run(session_id) is not None:
            raise ValueError("源会话任务运行中，等它结束再复制")
        record = self.store.session_by_id(session_id)
        new_id = f"sess_{uuid.uuid4().hex}"
        title = (record["title"] or "未命名会话")[:74] + " 副本"
        # 目录树复制（不复制 uploads/ 临时件）
        src_root = self.data_root / "users" / user_id / "sessions" / session_id
        dst_root = self.data_root / "users" / user_id / "sessions" / new_id
        if src_root.is_dir():
            shutil.copytree(
                src_root, dst_root,
                ignore=shutil.ignore_patterns("uploads"),
            )
        trust_source = self.data_root / "skill_trust" / session_id
        if trust_source.is_dir():
            shutil.copytree(trust_source, self.data_root / "skill_trust" / new_id)
        # DB 记录复制（messages 遵守 cutoff、summary、session_files 重映射路径）
        self.store.clone_session(session_id, new_id, user_id, title)
        # session_files 的 path 指向旧 session 目录 → 改写为新目录
        with self.store.connect() as db:
            db.execute(
                "UPDATE session_files SET path=REPLACE(path, ?, ?) WHERE session_id=?",
                (f"/sessions/{session_id}/", f"/sessions/{new_id}/", new_id),
            )
        # 通过标准创建路径装配内存态（_restore_id 分支会恢复历史/挂载/附件映射）
        return self.create_session(
            user_id=user_id, title=title, _restore_id=new_id,
        )

    # ---------- 管理面（仅 admin 端口暴露；用户面路由不含这些入口） ----------

    def evict_session(self, session_id: str) -> bool:
        """驱逐内存态 Session（取消在跑 Run、丢弃 Agent）；DB 历史保留。"""
        with self._lock:
            state = self.sessions.pop(session_id, None)
        if state is None:
            return False
        run = state.active_run_holder["run"]
        if run is not None and not run.finished:
            run.request_cancel()
        else:
            state.agent.close()
        return True

    def evict_all_sessions(self) -> int:
        """配置变更后调用：驱逐全部内存态 Session，下次访问按新配置重装配。"""
        with self._lock:
            ids = list(self.sessions)
        evicted = sum(1 for sid in ids if self.evict_session(sid))
        return evicted

    # ---------- 用户级模型解析 ----------

    def _agent_vision_settings(self, settings: Settings, snapshot: dict | None, user_id: str = "") -> Settings:
        vision_id = (snapshot or {}).get("default_vision_model_id")
        if not vision_id:
            return settings
        if self.store.is_human_user(user_id) and vision_id not in {row["model_id"] for row in self.store.allowed_model_rows(user_id)}:
            return settings
        row = self.store.model_by_id(vision_id)
        if row is None or not row["vision"]:
            raise ValueError("智能体的默认视觉模型已删除或不再具备视觉能力，请管理员重新配置")
        return replace(settings, vision_model=model_from_row(row, settings.text_model))

    def effective_settings_for(
        self, user_id: str, session_id: str | None = None
    ) -> Settings:
        """Resolve all three user model roles strictly inside the dispatched access scope."""
        if not self.store.is_human_user(user_id):
            return self._unrestricted_settings_for(user_id, session_id)
        settings = resolve_provider_settings(self._base_settings, self.store)
        self.settings = settings
        rows = self.store.allowed_model_rows(user_id)
        if not rows:
            access = self.store.user_model_access(user_id)
            if (not settings.registry_managed and not self.store.list_providers()
                    and all(value is None for value in access.values())):
                return settings  # Explicit in-process model configuration without a registry.
            return replace(settings, text_model=ModelConfig("unconfigured", "", "https://invalid.unconfigured",
                           ca_file=settings.text_model.ca_file), text_model_vision=False,
                           sub_model=None, sub_model_vision=False, vision_model=None)
        allowed = {row["model_id"]: row for row in rows}
        prefs = self.store.user_model_prefs(user_id)
        record = self.store.session_by_id(session_id) if session_id else None
        candidates = [(record or {}).get("model_override_id"), prefs["main_model_id"], settings.text_model.model_id]
        main = next((allowed[mid] for mid in candidates if mid in allowed), rows[0])
        text = model_from_row(main, settings.text_model)
        sub = allowed.get(prefs["sub_model_id"])
        vision = allowed.get(prefs["vision_model_id"])
        if vision is not None and not vision["vision"]:
            vision = None
        if vision is None and not main["vision"]:
            vision_rows = [row for row in rows if row["vision"]]
            vision = next((row for row in vision_rows if row["provider_id"] == main["provider_id"]),
                          vision_rows[0] if vision_rows else None)
        return replace(settings, text_model=text, text_model_vision=bool(main["vision"]),
                       sub_model=model_from_row(sub, settings.text_model) if sub else None,
                       sub_model_vision=bool(sub and sub["vision"]),
                       vision_model=model_from_row(vision, settings.text_model) if vision else None)

    def _unrestricted_settings_for(
        self, user_id: str, session_id: str | None = None
    ) -> Settings:
        """按优先级解析某用户（某会话）的生效配置：

        主智能体：会话覆盖 > 用户主模型偏好 > 注册表激活模型
        子智能体：用户子模型偏好 > 跟随主智能体
        视觉智能体：用户视觉偏好 > 主模型原生视觉（None）> 注册表视觉兜底
        引用了已删除模型的偏好/覆盖在此静默回退（存储层删除时也会主动清理）。
        """
        settings = resolve_provider_settings(self._base_settings, self.store)
        self.settings = settings
        prefs = self.store.user_model_prefs(user_id) if user_id else Store._empty_prefs()
        override_id = None
        if session_id:
            record = self.store.session_by_id(session_id)
            override_id = (record or {}).get("model_override_id")
        main_id = override_id or prefs["main_model_id"]
        if (
            main_id is None
            and prefs["sub_model_id"] is None
            and prefs["vision_model_id"] is None
        ):
            return settings

        text_model, text_vision = settings.text_model, settings.text_model_vision
        vision_model = settings.vision_model
        main_row = self.store.model_by_id(main_id) if main_id else None
        if main_row is not None:
            text_model = model_from_row(main_row, settings.text_model)
            text_vision = bool(main_row["vision"])

        sub_model, sub_vision = settings.sub_model, settings.sub_model_vision
        if prefs["sub_model_id"]:
            sub_row = self.store.model_by_id(prefs["sub_model_id"])
            if sub_row is not None:
                sub_model = model_from_row(sub_row, settings.text_model)
                sub_vision = bool(sub_row["vision"])

        if prefs["vision_model_id"]:
            vision_row = self.store.model_by_id(prefs["vision_model_id"])
            if vision_row is not None and vision_row["vision"]:
                vision_model = model_from_row(vision_row, settings.text_model)
        elif main_row is not None:
            # 主模型被用户显式更换且未指定视觉模型：按主模型视觉能力重推
            if text_vision:
                vision_model = None
            else:
                fallback = self.store.first_vision_model(
                    prefer_provider=main_row["provider_id"]
                )
                vision_model = (
                    model_from_row(fallback, settings.text_model)
                    if fallback else settings.vision_model
                )

        return replace(
            settings,
            text_model=text_model,
            text_model_vision=text_vision,
            sub_model=sub_model,
            sub_model_vision=sub_vision,
            vision_model=vision_model,
        )

    def reload_config(self) -> dict:
        """重读配置并驱逐全部在线 Session（配置变更即时全员生效）。

        模型只来自 Provider 注册表；部署配置保持进程启动时的值。
        激活模型有视觉能力时不再配 OCR 兜底视觉模型；无视觉时自动选用
        注册表中第一个视觉模型（优先同 Provider）。
        """
        settings = resolve_provider_settings(self._base_settings, self.store)
        self.settings = settings
        evicted = self.evict_all_sessions()
        return {
            "text_model": settings.text_model.name,
            "text_model_vision": settings.text_model_vision,
            "vision_model": settings.vision_model.name if settings.vision_model else None,
            "evicted_sessions": evicted,
        }

    def admin_sessions(self, user_id: str) -> list[dict]:
        """某用户的 Session 列表，附内存态与上下文占用（未加载的不唤醒）。"""
        result = []
        for row in self.store.sessions(user_id):
            info = {
                "id": row["id"], "title": row["title"],
                "created_at": row["created_at"], "updated_at": row["updated_at"],
                "loaded": row["id"] in self.sessions,
            }
            if info["loaded"]:
                stats = self.sessions[row["id"]].agent.context_stats()
                info["context_percent"] = stats["percent"]
                info["message_count"] = stats["message_count"]
            result.append(info)
        return result

    @coordinated_session
    def delete_session_admin(self, session_id: str) -> None:
        """删除 Session：内存驱逐 + DB 记录（FK 级联消息/挂载）+ 磁盘目录。"""
        record = self.store.session_by_id(session_id)
        if record is None:
            raise KeyError(f"未知会话：{session_id}")
        if self.replicas and self.active_run(session_id):
            raise ValueError("会话有执行中的任务，请停止后再删除")
        self.evict_session(session_id)
        self.store.delete_session(session_id, record["user_id"])
        target = (self.data_root / "users" / record["user_id"] / "sessions" / session_id).resolve()
        if not target.is_relative_to(self.data_root / "users") or target == self.data_root / "users":
            raise ValueError("Session 目录超出数据边界")
        shutil.rmtree(target, ignore_errors=True)

        self.remove_script_trust(session_id)

    def remove_script_trust(self, session_id: str) -> None:
        from umeko.skill_layout import checked
        target = checked(self.data_root / "skill_trust", session_id)
        if target.is_dir():
            shutil.rmtree(target)

    def delete_user_admin(self, user_id: str) -> None:
        """删除用户：驱逐其全部内存态 Session + DB 级联 + 磁盘目录。"""
        target = (self.data_root / "users" / user_id).resolve()
        if not target.is_relative_to(self.data_root / "users") or target == self.data_root / "users":
            raise ValueError("用户目录超出数据边界")
        tasks = []
        task_service = getattr(self, "task_service", None)
        task_lock = task_service._lock if task_service else nullcontext()
        with task_lock, self.store.connect() as db:
            db.begin_write()
            if hasattr(self, "task_service"):
                tasks = db.execute("SELECT id,status FROM service_tasks WHERE user_id=?", (user_id,)).fetchall()
                if any(t["status"] not in {"completed", "failed", "cancelled"}
                       or t["id"] in task_service._active for t in tasks):
                    raise ValueError("该账号仍有排队或执行中的任务，请先在资源监控中停止，并等待任务结束后再删除")
                for task in tasks:
                    task_service._directory(task["id"])
            sessions = db.execute("SELECT id FROM agent_sessions WHERE user_id=?" + (" FOR UPDATE" if self.replicas else ""),
                                  (user_id,)).fetchall()
            if self.replicas and db.execute(
                "SELECT 1 FROM replica_runs r JOIN agent_sessions s ON s.id=r.session_id "
                "WHERE s.user_id=? AND r.status IN ('queued','running','cancelling') LIMIT 1", (user_id,),
            ).fetchone():
                raise ValueError("该账号仍有执行中的会话，请停止后再删除")
            self.store.delete_user(user_id, connection=db)
        for row in sessions:
            self.evict_session(row["id"])
            self.remove_script_trust(row["id"])
        shutil.rmtree(target, ignore_errors=True)
        for task in tasks:
            self.task_service._remove_staging(task["id"])

    def delete_service_account_admin(self, account_id: str) -> None:
        with self.store.connect() as db:
            row = db.execute("SELECT user_id FROM service_accounts WHERE id=?", (account_id,)).fetchone()
        if row is None:
            raise KeyError("服务账号不存在")
        self.delete_user_admin(row["user_id"])

    # ---------- 客户端 Skill 资源 ----------

    @staticmethod
    def _resource_kind(kind: str) -> str:
        if kind != "skills":
            raise ValueError("资源类型只能是 skills")
        return kind

    def client_resources(self, session_id: str, kind: str) -> list[dict]:
        session = self.get_session(session_id)
        kind = self._resource_kind(kind)
        session.mounted_resources = self.store.resource_mounts(session_id)
        directory = session.root / "client" / kind
        resources = []
        for pack_name, path in entries(directory).items():
            if parse_skill_pack_text(path.read_text(encoding="utf-8")) is None:
                continue
            resources.append({
                "kind": kind,
                "name": pack_name + ".md",
                "mounted": pack_name + ".md" in session.mounted_resources[kind],
                "builtin": pack_name + ".md" in session.builtin_resources[kind],
                "files": [{**file, "readonly": protected_name(file["path"])}
                          for file in file_metadata(directory, pack_name, include_directories=True)],
            })
        return resources

    @staticmethod
    def _validate_resource(content: str) -> None:
        if parse_skill_pack_text(content) is None:
            raise ValueError(
                "Skill 格式无效：文件必须以 --- 开始和结束 front matter，"
                "并包含非空的 name 与 description"
            )

    def client_resource(self, session_id: str, kind: str, name: str) -> tuple[Path, bool]:
        session = self.get_session(session_id)
        kind = self._resource_kind(kind)
        clean_name = Path(name).name
        if clean_name != name or not clean_name.lower().endswith(".md"):
            raise ValueError("资源名必须是单个 .md 文件名")
        path = entry_path(session.root / "client" / kind, clean_name)
        if not path.is_file():
            raise FileNotFoundError(name)
        self._validate_resource(path.read_text(encoding="utf-8"))
        return path, clean_name in session.mounted_resources[kind]

    @coordinated_workspace_write
    def create_client_resource(
        self, session_id: str, kind: str, name: str, content: str
    ) -> dict:
        session = self.get_session(session_id)
        kind = self._resource_kind(kind)
        clean_name = Path(name).name.strip()
        if clean_name != name or not clean_name.lower().endswith(".md"):
            raise ValueError("资源名必须是单个 .md 文件名")
        self._validate_resource(content)
        directory = session.root / "client" / kind
        path = entry_path(directory, clean_name, create=True)
        if path.exists():
            raise ValueError(f"资源已存在：{clean_name}")
        guard_skill_write(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return {
            "kind": kind, "name": clean_name, "mounted": False,
            "builtin": False, "content": content,
        }

    @coordinated_workspace_write
    def generate_client_resource(
        self, session_id: str, kind: str, name: str, description: str
    ) -> dict:
        session = self.get_session(session_id)
        kind = self._resource_kind(kind)
        result = session.session.create_skill(name, description)
        if "生成失败" in result or result.startswith("错误"):
            raise ValueError(result)
        path, mounted = self.client_resource(session_id, kind, f"{name.strip().lower()}.md")
        return {
            "kind": kind, "name": f"{name.strip().lower()}.md", "mounted": mounted,
            "builtin": False, "content": path.read_text(encoding="utf-8"),
        }

    @coordinated_workspace_write
    def delete_client_resource(self, session_id: str, kind: str, name: str) -> None:
        session = self.get_session(session_id)
        path, _ = self.client_resource(session_id, kind, name)
        if name in session.builtin_resources[kind]:
            raise ValueError("系统默认资源不能删除")
        session.mounted_resources[kind].discard(name)
        self.store.set_resource_mount(session_id, kind, name, False)
        if path.name == "SKILL.md":
            guard_skill_write(path.parent)
            shutil.rmtree(path.parent)
        else:
            path.unlink()
        self._sync_mounted_resources(session)

    @coordinated_workspace_write
    def update_client_resource(
        self,
        session_id: str,
        kind: str,
        name: str,
        *,
        content: str | None = None,
        mounted: bool | None = None,
    ) -> dict:
        session = self.get_session(session_id)
        path, current_mounted = self.client_resource(session_id, kind, name)
        if content is not None:
            self._validate_resource(content)
            guard_skill_write(path)
            path.write_text(content, encoding="utf-8")
        if mounted is not None:
            if mounted:
                session.mounted_resources[kind].add(name)
            else:
                session.mounted_resources[kind].discard(name)
            self.store.set_resource_mount(session_id, kind, name, mounted)
            current_mounted = mounted
        self._sync_mounted_resources(session)
        return {
            "kind": kind,
            "name": name,
            "mounted": current_mounted,
            "builtin": name in session.builtin_resources[kind],
            "content": path.read_text(encoding="utf-8"),
        }

    def _sync_mounted_resources(self, session: SessionState) -> None:
        """The persisted mount flag selects catalogue entries, never loads bodies."""
        names = set()
        missing = []
        for name in sorted(session.mounted_resources["skills"]):
            path = entry_path(session.root / "client" / "skills", name)
            if not path.is_file():
                missing.append(name)
                continue
            parsed = parse_skill_pack_text(path.read_text(encoding="utf-8"))
            if parsed is not None:
                names.add(parsed.name)
        for name in missing:
            session.mounted_resources["skills"].discard(name)
            self.store.set_resource_mount(session.id, "skills", name, False)
        # Machine tasks expose their Agent's permitted skills automatically;
        # ordinary Web sessions expose only explicitly enabled entries.
        if session.agent_snapshot is None:
            session.session.catalog_skill_names = names

    # ---------- 附件与产物 ----------

    def get_run(self, run_id: str) -> Run:
        try:
            return self.run_manager.get(run_id)
        except KeyError as exc:
            raise KeyError(f"未知 Run：{run_id}") from exc

    @coordinated_workspace_write
    def save_file(self, session_id: str, filename: str, content: bytes) -> tuple[str, Path]:
        session = self.get_session(session_id)
        file_id = f"file_{uuid.uuid4().hex}"
        clean_name = Path(filename).name.strip()
        if not clean_name:
            raise ValueError("文件名不能为空")
        directory = session.root / "attachments"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / clean_name
        stem, suffix, counter = path.stem, path.suffix, 1
        while path.exists():
            path = directory / f"{stem}_{counter}{suffix}"
            counter += 1
        path.write_bytes(content)
        session.files[file_id] = path
        if self.checkpoints is None:
            self.store.add_session_file(session_id, file_id, path)
        else:
            self._publish_workspace(session, lambda db: self.store.add_session_file(
                session_id, file_id, path, workspace_root=session.root, connection=db))
        return file_id, path

    @coordinated_workspace_write
    def attach_workspace_file(self, session_id: str, relative_path: str) -> tuple[str, Path]:
        session = self.get_session(session_id)
        path = self.workspace_file(session_id, relative_path)
        file_id = f"file_{uuid.uuid4().hex}"
        session.files[file_id] = path
        if self.checkpoints is None:
            self.store.add_session_file(session_id, file_id, path)
        else:
            self._publish_workspace(session, lambda db: self.store.add_session_file(
                session_id, file_id, path, workspace_root=session.root, connection=db))
        return file_id, path

    def artifacts(self, session_id: str) -> list[dict]:
        session = self.get_session(session_id)
        result = []
        for path in sorted(session.root.rglob("*")):
            if not path.is_file() or "uploads" in path.parts:
                continue
            relative = path.relative_to(session.root).as_posix()
            artifact_id = hashlib.sha256(relative.encode()).hexdigest()[:20]
            result.append({
                "id": artifact_id,
                "name": relative,
                "kind": _artifact_kind(path),
                "size": path.stat().st_size,
                "download_url": f"/v1/sessions/{session_id}/artifacts/{artifact_id}/content",
                "_path": path,
            })
        return result

    def artifact(self, session_id: str, artifact_id: str) -> tuple[Path, str]:
        for item in self.artifacts(session_id):
            if item["id"] == artifact_id:
                path = item["_path"]
                return path, mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        raise KeyError(f"未知产物：{artifact_id}")
