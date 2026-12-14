from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import threading
import uuid
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath

from umeko.llm.concurrency import set_model_limit, validate_limit
from umeko.host.database import DatabaseIntegrityError, connect_database

_model_updates_lock = threading.Lock()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Store:
    """用户、会话、配置及机器任务使用的共享数据库。"""

    def __init__(self, path: str | Path, *, database_url: str | None = None):
        self._database_url = database_url
        self.path = None if database_url else Path(path)
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init()

    @classmethod
    def from_settings(cls, settings, data_root=None):
        root = settings.data_root if data_root is None else data_root
        return cls(Path(root) / "umeko.db", database_url=settings.database_url)

    @property
    def backend(self) -> str:
        return "postgresql" if self._database_url else "sqlite"

    def connect(self):
        return connect_database(self.path, self._database_url)

    def database_bytes(self) -> int:
        if self.path is None:
            with self.connect() as db:
                return db.execute("SELECT pg_database_size(current_database())").fetchone()[0]
        wal = self.path.with_name(self.path.name + "-wal")
        return sum(p.stat().st_size for p in (self.path, wal) if p.is_file())

    def _init(self):
        with self.connect() as db:
            db.lock_schema()
            db.executescript(f"""
            CREATE TABLE IF NOT EXISTS users (
              id TEXT PRIMARY KEY, username TEXT NOT NULL {db.case_insensitive_unique},
              password_hash TEXT NOT NULL, created_at TEXT NOT NULL,
              avatar {db.binary_type}, avatar_mime TEXT
            );
            CREATE TABLE IF NOT EXISTS auth_tokens (
              token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              expires_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS agent_sessions (
              id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              title TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
              context_summary TEXT, context_cutoff_id BIGINT NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_agent_sessions_user_updated
              ON agent_sessions(user_id, updated_at DESC);
            CREATE TABLE IF NOT EXISTS messages (
              id {db.primary_id},
              session_id TEXT NOT NULL REFERENCES agent_sessions(id) ON DELETE CASCADE,
              role TEXT NOT NULL, content TEXT NOT NULL, attachments TEXT NOT NULL DEFAULT '[]',
              created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_messages_session_id ON messages(session_id, id);
            CREATE TABLE IF NOT EXISTS resource_mounts (
              session_id TEXT NOT NULL REFERENCES agent_sessions(id) ON DELETE CASCADE,
              kind TEXT NOT NULL CHECK(kind IN ('skills')),
              name TEXT NOT NULL,
              created_at TEXT NOT NULL,
              PRIMARY KEY(session_id, kind, name)
            );
            CREATE TABLE IF NOT EXISTS app_config (
              key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS browser_probes (
              id TEXT PRIMARY KEY, expires_at TEXT NOT NULL, result TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS providers (
              id TEXT PRIMARY KEY, name TEXT NOT NULL {db.case_insensitive_unique},
              base_url TEXT NOT NULL, api_key TEXT NOT NULL, proxy TEXT,
              created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS provider_models (
              id TEXT PRIMARY KEY,
              provider_id TEXT NOT NULL REFERENCES providers(id) ON DELETE CASCADE,
              name TEXT NOT NULL, vision INTEGER NOT NULL DEFAULT 0,
              created_at TEXT NOT NULL,
              max_concurrent_requests INTEGER NOT NULL DEFAULT 0 CHECK(max_concurrent_requests >= 0),
              user_enabled INTEGER NOT NULL DEFAULT 1 CHECK(user_enabled IN (0,1)),
              UNIQUE(provider_id, name)
            );
            CREATE TABLE IF NOT EXISTS user_model_prefs (
              user_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
              main_model_id TEXT, sub_model_id TEXT, vision_model_id TEXT,
              updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS user_model_access (
              user_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
              allowed_provider_ids TEXT, allowed_model_ids TEXT,
              updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS tool_dispatch (
              name TEXT PRIMARY KEY, enabled INTEGER NOT NULL CHECK(enabled IN (0,1))
            );
            CREATE TABLE IF NOT EXISTS user_tool_access (
              user_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
              allowed_tool_names TEXT, updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS tool_events (
              id {db.primary_id},
              session_id TEXT NOT NULL REFERENCES agent_sessions(id) ON DELETE CASCADE,
              run_id TEXT,
              agent TEXT NOT NULL DEFAULT 'main',
              name TEXT NOT NULL,
              arguments TEXT,
              result TEXT,
              created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_tool_events_session
              ON tool_events(session_id, id);
            CREATE TABLE IF NOT EXISTS session_files (
              file_id TEXT PRIMARY KEY,
              session_id TEXT NOT NULL REFERENCES agent_sessions(id) ON DELETE CASCADE,
              path TEXT NOT NULL,
              created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS default_skills (
              name TEXT PRIMARY KEY,
              content TEXT NOT NULL,
              updated_at TEXT NOT NULL
            );
            """)
            if db.postgres:
                db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_username ON users(lower(username))")
                db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_providers_name ON providers(lower(name))")
            model_cols = db.columns("provider_models")
            if "max_concurrent_requests" not in model_cols:
                db.execute("ALTER TABLE provider_models ADD COLUMN max_concurrent_requests "
                           "INTEGER NOT NULL DEFAULT 0 CHECK(max_concurrent_requests >= 0)")
            if "user_enabled" not in model_cols:
                db.execute("ALTER TABLE provider_models ADD COLUMN user_enabled "
                           "INTEGER NOT NULL DEFAULT 1 CHECK(user_enabled IN (0,1))")
            cols = db.columns("users")
            if "role" not in cols:
                db.execute(
                    "ALTER TABLE users ADD COLUMN role TEXT NOT NULL DEFAULT 'user'"
                )
            if "kind" not in cols:
                db.execute("ALTER TABLE users ADD COLUMN kind TEXT NOT NULL DEFAULT 'human'")
            # 旧库迁移：agent_sessions 补 model_override_id 列（用户会话级模型覆盖）
            session_cols = db.columns("agent_sessions")
            if "model_override_id" not in session_cols:
                db.execute(
                    "ALTER TABLE agent_sessions ADD COLUMN model_override_id TEXT"
                )
            if "purpose" not in session_cols:
                db.execute("ALTER TABLE agent_sessions ADD COLUMN purpose TEXT NOT NULL DEFAULT 'chat'")
            # 旧库迁移：default_skills 补 enabled 列（管理员停用/启用，停用不下发）
            skill_cols = db.columns("default_skills")
            if skill_cols and "enabled" not in skill_cols:
                db.execute(
                    "ALTER TABLE default_skills ADD COLUMN enabled INTEGER NOT NULL DEFAULT 1"
                )
            self._migrate_tool_names(db)
            if not db.postgres:
                db.execute("PRAGMA optimize")

    @staticmethod
    def _migrate_tool_names(db):
        """Preserve grants and disabled flags when a capability is renamed."""
        from umeko.tool_catalog import TOOL_ALIASES, canonical_tool_name
        position = "strpos" if db.postgres else "instr"
        for old, current in TOOL_ALIASES.items():
            # An explicitly configured current name wins over a legacy row.
            db.execute("INSERT INTO tool_dispatch(name,enabled) "
                       "SELECT ?,enabled FROM tool_dispatch WHERE name=? ON CONFLICT(name) DO NOTHING",
                       (current, old))
            db.execute("DELETE FROM tool_dispatch WHERE name=?", (old,))
            rows = db.execute("SELECT user_id,allowed_tool_names FROM user_tool_access "
                              f"WHERE {position}(allowed_tool_names,?)>0", (old,)).fetchall()
            for row in rows:
                names = json.loads(row["allowed_tool_names"])
                renamed = list(dict.fromkeys(canonical_tool_name(name) for name in names))
                if renamed != names:
                    db.execute("UPDATE user_tool_access SET allowed_tool_names=?,updated_at=? WHERE user_id=?",
                               (json.dumps(renamed), _now(), row["user_id"]))

    @staticmethod
    def hash_password(password: str, salt: bytes | None = None) -> str:
        salt = salt or secrets.token_bytes(16)
        digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)
        return f"scrypt${salt.hex()}${digest.hex()}"

    @classmethod
    def verify_password(cls, password: str, encoded: str) -> bool:
        try:
            _, salt_hex, expected = encoded.split("$", 2)
            actual = cls.hash_password(password, bytes.fromhex(salt_hex)).split("$", 2)[2]
            return hmac.compare_digest(actual, expected)
        except (ValueError, TypeError):
            return False

    def create_user(self, username: str, password: str, role: str = "user", *, connection=None) -> dict:
        username = username.strip()
        if len(username) < 3 or len(password) < 4:
            raise ValueError("用户名至少 3 个字符，密码至少 4 个字符")
        if role not in {"user", "admin"}:
            raise ValueError("role 只能是 user 或 admin")
        user = {
            "id": f"usr_{uuid.uuid4().hex}", "username": username,
            "created_at": _now(), "avatar_url": None, "role": role,
        }
        try:
            with (self.connect() if connection is None else nullcontext(connection)) as db:
                db.execute(
                    "INSERT INTO users(id,username,password_hash,created_at,role) VALUES (?,?,?,?,?)", (
                        user["id"], username, self.hash_password(password),
                        user["created_at"], role,
                    ),
                )
        except DatabaseIntegrityError as exc:
            raise ValueError("用户名已存在") from exc
        return user

    def create_first_admin(self, username: str, password: str) -> bool:
        with self.connect() as db:
            db.begin_write()
            if db.execute("SELECT 1 FROM users WHERE role='admin' LIMIT 1").fetchone():
                return False
            self.create_user(username, password, role="admin", connection=db)
            return True

    LOCAL_USERNAME = "local"

    def ensure_local_user(self) -> dict:
        """本地 IDE 场景的隐式单用户：不存在则以不可用口令创建。"""
        with self.connect() as db:
            row = db.execute(
                f"SELECT * FROM users WHERE {db.case_insensitive_eq('username')}", (self.LOCAL_USERNAME,)
            ).fetchone()
        if row:
            return {
                "id": row["id"], "username": row["username"],
                "avatar_url": "/v1/auth/avatar" if row["avatar"] is not None else None,
            }
        return self.create_user(self.LOCAL_USERNAME, secrets.token_urlsafe(24))

    @staticmethod
    def _user_view(row) -> dict:
        return {
            "id": row["id"], "username": row["username"],
            "role": row["role"] if "role" in row.keys() else "user",
            "avatar_url": "/v1/auth/avatar" if row["avatar"] is not None else None,
        }

    def authenticate(self, username: str, password: str) -> dict | None:
        with self.connect() as db:
            row = db.execute(f"SELECT * FROM users WHERE {db.case_insensitive_eq('username')}",
                             (username.strip(),)).fetchone()
        if row and row["kind"] == "human" and self.verify_password(password, row["password_hash"]):
            return self._user_view(row)
        return None

    def list_users(self) -> list[dict]:
        with self.connect() as db:
            rows = db.execute("""
              SELECT users.*, COUNT(agent_sessions.id) AS session_count
              FROM users LEFT JOIN agent_sessions ON agent_sessions.user_id=users.id
              WHERE users.kind='human'
              GROUP BY users.id ORDER BY users.created_at
            """).fetchall()
        return [
            {**self._user_view(row), "created_at": row["created_at"],
             "session_count": row["session_count"]}
            for row in rows
        ]

    def set_role(self, user_id: str, role: str) -> None:
        if role not in {"user", "admin"}:
            raise ValueError("role 只能是 user 或 admin")
        with self.connect() as db:
            db.begin_write()
            if role == "user":
                admin_count = db.execute(
                    "SELECT COUNT(*) AS c FROM users WHERE role='admin' AND id!=?",
                    (user_id,),
                ).fetchone()["c"]
                if admin_count == 0:
                    raise ValueError("至少需要保留一个管理员")
            result = db.execute("UPDATE users SET role=? WHERE id=?", (role, user_id))
        if not result.rowcount:
            raise KeyError(user_id)

    def set_password(self, user_id: str, password: str) -> None:
        if len(password) < 4:
            raise ValueError("密码至少 4 个字符")
        with self.connect() as db:
            result = db.execute(
                "UPDATE users SET password_hash=? WHERE id=?",
                (self.hash_password(password), user_id),
            )
        if not result.rowcount:
            raise KeyError(user_id)

    def delete_user(self, user_id: str, *, connection=None) -> None:
        if connection is None:
            with self.connect() as db:
                db.begin_write()
                self.delete_user(user_id, connection=db)
            return
        row = connection.execute("SELECT role FROM users WHERE id=?", (user_id,)).fetchone()
        if row is None:
            raise KeyError(user_id)
        if row["role"] == "admin":
            admin_count = connection.execute(
                "SELECT COUNT(*) AS c FROM users WHERE role='admin'"
            ).fetchone()["c"]
            if admin_count <= 1:
                raise ValueError("至少需要保留一个管理员")
        connection.execute("DELETE FROM users WHERE id=?", (user_id,))  # FK 级联清 Session/消息/令牌

    def has_admin(self) -> bool:
        with self.connect() as db:
            return db.execute(
                "SELECT COUNT(*) AS c FROM users WHERE role='admin'"
            ).fetchone()["c"] > 0

    # ---- Provider / Model 注册表（管理面、CLI 和本地工作台共用） ----

    def list_providers(self) -> list[dict]:
        with self.connect() as db:
            providers = db.execute(
                "SELECT * FROM providers ORDER BY created_at"
            ).fetchall()
            models = db.execute(
                "SELECT * FROM provider_models ORDER BY created_at"
            ).fetchall()
        by_pid: dict[str, list[dict]] = {}
        for m in models:
            by_pid.setdefault(m["provider_id"], []).append(
                {"id": m["id"], "name": m["name"], "vision": bool(m["vision"]),
                 "max_concurrent_requests": m["max_concurrent_requests"],
                 "user_enabled": bool(m["user_enabled"])}
            )
        return [
            {
                "id": p["id"], "name": p["name"], "base_url": p["base_url"],
                "api_key": p["api_key"], "proxy": p["proxy"],
                "created_at": p["created_at"],
                "models": by_pid.get(p["id"], []),
            }
            for p in providers
        ]

    def create_provider(
        self, name: str, base_url: str, api_key: str, proxy: str | None = None
    ) -> dict:
        name = name.strip()
        if not name or not base_url.strip() or not api_key.strip():
            raise ValueError("名称、base_url、api_key 均不能为空")
        pid = f"prv_{uuid.uuid4().hex}"
        try:
            with self.connect() as db:
                db.execute(
                    "INSERT INTO providers VALUES (?,?,?,?,?,?)",
                    (pid, name, base_url.strip(), api_key.strip(),
                     (proxy or "").strip() or None, _now()),
                )
        except DatabaseIntegrityError as exc:
            raise ValueError("Provider 名称已存在") from exc
        return {"id": pid, "name": name}

    def update_provider(self, provider_id: str, **fields) -> None:
        allowed = {"name", "base_url", "api_key", "proxy"}
        updates = {
            k: (v.strip() if isinstance(v, str) else v)
            for k, v in fields.items() if k in allowed
        }
        if not updates:
            return
        clause = ",".join(f"{k}=?" for k in updates)
        with self.connect() as db:
            result = db.execute(
                f"UPDATE providers SET {clause} WHERE id=?",
                (*updates.values(), provider_id),
            )
        if not result.rowcount:
            raise KeyError(provider_id)

    def delete_provider(self, provider_id: str) -> None:
        with self.connect() as db:
            model_ids = [
                row["id"]
                for row in db.execute(
                    "SELECT id FROM provider_models WHERE provider_id=?", (provider_id,)
                ).fetchall()
            ]
            result = db.execute("DELETE FROM providers WHERE id=?", (provider_id,))
            if not result.rowcount:
                raise KeyError(provider_id)
            self._drop_model_references(db, model_ids, [provider_id])
            # 激活模型随级联消失时清掉激活指针
            row = db.execute(
                "SELECT value FROM app_config WHERE key='ACTIVE_MODEL_ID'"
            ).fetchone()
            if row and db.execute(
                "SELECT id FROM provider_models WHERE id=?", (row["value"],)
            ).fetchone() is None:
                db.execute("DELETE FROM app_config WHERE key='ACTIVE_MODEL_ID'")

    @staticmethod
    def _drop_model_references(db, model_ids: list[str], provider_ids: tuple[str, ...] | list[str] = ()) -> None:
        """模型被删除时，同步清掉用户偏好与会话覆盖里的悬空引用。"""
        for mid in model_ids:
            db.execute(
                "UPDATE user_model_prefs SET main_model_id=NULL WHERE main_model_id=?",
                (mid,),
            )
            db.execute(
                "UPDATE user_model_prefs SET sub_model_id=NULL WHERE sub_model_id=?",
                (mid,),
            )
            db.execute(
                "UPDATE user_model_prefs SET vision_model_id=NULL WHERE vision_model_id=?",
                (mid,),
            )
            db.execute(
                "UPDATE agent_sessions SET model_override_id=NULL "
                "WHERE model_override_id=?",
                (mid,),
            )
        # Prune deleted entries while preserving explicit empty scopes (deny all).
        for row in db.execute("SELECT * FROM user_model_access").fetchall():
            updates = {}
            for key, removed in (("allowed_model_ids", model_ids), ("allowed_provider_ids", provider_ids)):
                if row[key] is not None:
                    current = json.loads(row[key])
                    remaining = [value for value in current if value not in removed]
                    if remaining != current:
                        updates[key] = json.dumps(remaining)
            if updates:
                clause = ",".join(f"{key}=?" for key in updates)
                db.execute(f"UPDATE user_model_access SET {clause},updated_at=? WHERE user_id=?",
                           (*updates.values(), _now(), row["user_id"]))

    def add_model(
        self, provider_id: str, name: str, vision: bool = False,
        max_concurrent_requests: int = 0,
        user_enabled: bool = True,
    ) -> dict:
        name = name.strip()
        if not name:
            raise ValueError("模型名不能为空")
        limit = validate_limit(max_concurrent_requests)
        if not isinstance(user_enabled, bool):
            raise ValueError("user_enabled 必须是布尔值")
        mid = f"mdl_{uuid.uuid4().hex}"
        try:
            with self.connect() as db:
                db.execute(
                    "INSERT INTO provider_models (id,provider_id,name,vision,created_at,max_concurrent_requests,user_enabled) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (mid, provider_id, name, 1 if vision else 0, _now(), limit, int(user_enabled)),
                )
        except DatabaseIntegrityError as exc:
            raise ValueError("该 Provider 下模型已存在") from exc
        set_model_limit(mid, limit)
        return {"id": mid, "name": name, "vision": bool(vision), "max_concurrent_requests": limit,
                "user_enabled": user_enabled}

    def update_model(self, model_id: str, **fields) -> None:
        updates: dict = {}
        if "name" in fields and str(fields["name"]).strip():
            updates["name"] = str(fields["name"]).strip()
        if "vision" in fields:
            updates["vision"] = 1 if fields["vision"] else 0
        if "user_enabled" in fields:
            if not isinstance(fields["user_enabled"], bool):
                raise ValueError("user_enabled 必须是布尔值")
            updates["user_enabled"] = int(fields["user_enabled"])
        if "max_concurrent_requests" in fields:
            updates["max_concurrent_requests"] = validate_limit(fields["max_concurrent_requests"])
        if not updates:
            return
        clause = ",".join(f"{k}=?" for k in updates)
        # Keep committed settings and the live queue ordered across admin writes.
        with _model_updates_lock:
            with self.connect() as db:
                result = db.execute(
                    f"UPDATE provider_models SET {clause} WHERE id=?",
                    (*updates.values(), model_id),
                )
            if not result.rowcount:
                raise KeyError(model_id)
            if "max_concurrent_requests" in updates:
                set_model_limit(model_id, updates["max_concurrent_requests"])

    def delete_model(self, model_id: str) -> None:
        with self.connect() as db:
            result = db.execute("DELETE FROM provider_models WHERE id=?", (model_id,))
            if not result.rowcount:
                raise KeyError(model_id)
            db.execute(
                "DELETE FROM app_config WHERE key='ACTIVE_MODEL_ID' AND value=?",
                (model_id,),
            )
            self._drop_model_references(db, [model_id])

    def set_active_model(self, model_id: str | None) -> None:
        with self.connect() as db:
            if model_id is None:
                db.execute("DELETE FROM app_config WHERE key='ACTIVE_MODEL_ID'")
                return
            if db.execute(
                "SELECT id FROM provider_models WHERE id=?", (model_id,)
            ).fetchone() is None:
                raise KeyError(model_id)
            db.execute(
                "INSERT INTO app_config VALUES ('ACTIVE_MODEL_ID', ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (model_id, _now()),
            )

    def active_model(self) -> dict | None:
        with self.connect() as db:
            row = db.execute("""
              SELECT m.id AS model_id, m.name AS model, m.vision, m.max_concurrent_requests,
                     p.id AS provider_id, p.name AS provider,
                     p.base_url, p.api_key, p.proxy
              FROM app_config c
              JOIN provider_models m ON m.id = c.value
              JOIN providers p ON p.id = m.provider_id
              WHERE c.key='ACTIVE_MODEL_ID'
            """).fetchone()
        return dict(row) if row else None

    def model_by_id(self, model_id: str) -> dict | None:
        """按 id 取模型（含 Provider 凭据），形状与 active_model 一致。"""
        with self.connect() as db:
            row = db.execute("""
              SELECT m.id AS model_id, m.name AS model, m.vision, m.max_concurrent_requests,
                     p.id AS provider_id, p.name AS provider,
                     p.base_url, p.api_key, p.proxy
              FROM provider_models m
              JOIN providers p ON p.id = m.provider_id
              WHERE m.id=?
            """, (model_id,)).fetchone()
        return dict(row) if row else None

    # ---- 用户模型偏好（角色级：主/子/视觉智能体）与会话级覆盖 ----

    def is_human_user(self, user_id: str) -> bool:
        with self.connect() as db:
            return db.execute("SELECT 1 FROM users WHERE id=? AND kind='human'", (user_id,)).fetchone() is not None

    def tool_dispatch(self) -> list[dict]:
        from umeko.tool_catalog import tool_catalog
        with self.connect() as db:
            flags = {row["name"]: bool(row["enabled"]) for row in db.execute("SELECT * FROM tool_dispatch")}
        return [{**tool, "enabled": tool["required"] or flags.get(tool["name"], True)} for tool in tool_catalog()]

    def set_tool_dispatch(self, name: str, enabled: bool) -> dict:
        from umeko.tool_catalog import CONFIGURABLE_TOOLS, REQUIRED_TOOLS, canonical_tool_name
        name = canonical_tool_name(name)
        if name in REQUIRED_TOOLS:
            raise ValueError("机器任务答案提交是协议必需工具，不能停用")
        if name not in CONFIGURABLE_TOOLS:
            raise KeyError(name)
        if not isinstance(enabled, bool):
            raise ValueError("enabled 必须为布尔值")
        with self.connect() as db:
            db.execute("INSERT INTO tool_dispatch VALUES (?,?) "
                       "ON CONFLICT(name) DO UPDATE SET enabled=excluded.enabled", (name, int(enabled)))
        return next(tool for tool in self.tool_dispatch() if tool["name"] == name)

    def user_tool_access(self, user_id: str) -> dict:
        from umeko.tool_catalog import CONFIGURABLE_TOOLS, RETIRED_TOOLS
        with self.connect() as db:
            if db.execute("SELECT 1 FROM users WHERE id=? AND kind='human'", (user_id,)).fetchone() is None:
                raise KeyError(user_id)
            row = db.execute("SELECT allowed_tool_names FROM user_tool_access WHERE user_id=?", (user_id,)).fetchone()
        names = json.loads(row[0]) if row and row[0] is not None else None
        # A fixed-file grant must never become a grant to write arbitrary output files.
        # Keep the old row for the administrator's notice; saving cleans retired names.
        return {"allowed_tool_names": [name for name in names if name in CONFIGURABLE_TOOLS] if names is not None else None,
                "retired_tool_names": [name for name in names or [] if name in RETIRED_TOOLS]}

    def set_user_tool_access(self, user_id: str, allowed_tool_names: list[str] | None) -> dict:
        from umeko.tool_catalog import CONFIGURABLE_TOOLS, canonical_tool_name
        self.user_tool_access(user_id)
        if allowed_tool_names is not None:
            if not isinstance(allowed_tool_names, list) or any(not isinstance(name, str) for name in allowed_tool_names):
                raise ValueError("请选择有效的可配置工具，协议必需工具自动保留")
            allowed_tool_names = list(dict.fromkeys(canonical_tool_name(name) for name in allowed_tool_names))
            if not set(allowed_tool_names) <= CONFIGURABLE_TOOLS:
                raise ValueError("请选择有效的可配置工具，协议必需工具自动保留")
        with self.connect() as db:
            db.execute("INSERT INTO user_tool_access VALUES (?,?,?) ON CONFLICT(user_id) DO UPDATE SET "
                       "allowed_tool_names=excluded.allowed_tool_names, updated_at=excluded.updated_at",
                       (user_id, json.dumps(allowed_tool_names) if allowed_tool_names is not None else None, _now()))
        return self.user_tool_access(user_id)

    def effective_tool_names(self, user_id: str) -> frozenset[str]:
        from umeko.tool_catalog import REQUIRED_TOOLS
        scope = self.user_tool_access(user_id)["allowed_tool_names"] if self.is_human_user(user_id) else None
        return REQUIRED_TOOLS | frozenset(scope if scope is not None else (
            tool["name"] for tool in self.tool_dispatch() if tool["enabled"]))

    def user_model_access(self, user_id: str) -> dict:
        with self.connect() as db:
            if db.execute("SELECT 1 FROM users WHERE id=? AND kind='human'", (user_id,)).fetchone() is None:
                raise KeyError(user_id)
            row = db.execute("SELECT allowed_provider_ids,allowed_model_ids FROM user_model_access WHERE user_id=?",
                             (user_id,)).fetchone()
        return {key: json.loads(row[key]) if row and row[key] is not None else None
                for key in ("allowed_provider_ids", "allowed_model_ids")}

    def set_user_model_access(self, user_id: str, allowed_provider_ids: list[str] | None,
                              allowed_model_ids: list[str] | None) -> dict:
        with self.connect() as db:
            if db.execute("SELECT 1 FROM users WHERE id=? AND kind='human'", (user_id,)).fetchone() is None:
                raise KeyError(user_id)
            values = []
            for ids, table in ((allowed_provider_ids, "providers"), (allowed_model_ids, "provider_models")):
                if ids is not None:
                    if not isinstance(ids, list) or any(not isinstance(mid, str) for mid in ids):
                        raise ValueError("开放范围必须为 ID 数组或 null")
                    known = {row["id"] for row in db.execute(f"SELECT id FROM {table}")}
                    if not set(ids) <= known:
                        raise ValueError("选择的供应商或模型不存在，请刷新后重试")
                    ids = list(dict.fromkeys(ids))
                values.append(json.dumps(ids) if ids is not None else None)
            db.execute("INSERT INTO user_model_access VALUES (?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET "
                       "allowed_provider_ids=excluded.allowed_provider_ids, allowed_model_ids=excluded.allowed_model_ids, "
                       "updated_at=excluded.updated_at", (user_id, *values, _now()))
        return self.user_model_access(user_id)

    def allowed_model_rows(self, user_id: str) -> list[dict]:
        """Internal rows: humans inherit global dispatch or use explicit personal grants.

        Personal grants may include undispatched models, always within the provider scope.
        """
        human = self.is_human_user(user_id)
        access = self.user_model_access(user_id) if human else {"allowed_provider_ids": None, "allowed_model_ids": None}
        with self.connect() as db:
            rows = db.execute("""
              SELECT m.id AS model_id, m.name AS model, m.vision, m.max_concurrent_requests, m.user_enabled,
                     p.id AS provider_id, p.name AS provider, p.base_url, p.api_key, p.proxy
              FROM provider_models m JOIN providers p ON p.id=m.provider_id
              ORDER BY p.created_at,m.created_at,m.id
            """).fetchall()
        return [dict(row) for row in rows
                if (access["allowed_provider_ids"] is None or row["provider_id"] in access["allowed_provider_ids"])
                and (not human or (row["user_enabled"] if access["allowed_model_ids"] is None
                                   else row["model_id"] in access["allowed_model_ids"]))]

    def effective_user_model_prefs(self, user_id: str) -> dict:
        prefs = self.user_model_prefs(user_id)
        allowed = {row["model_id"]: row for row in self.allowed_model_rows(user_id)}
        return {key: mid if mid in allowed and (key != "vision_model_id" or allowed[mid]["vision"]) else None
                for key, mid in prefs.items()}

    @staticmethod
    def _empty_prefs() -> dict:
        return {
            "main_model_id": None, "sub_model_id": None, "vision_model_id": None,
        }

    def user_model_prefs(self, user_id: str) -> dict:
        with self.connect() as db:
            row = db.execute(
                "SELECT main_model_id, sub_model_id, vision_model_id "
                "FROM user_model_prefs WHERE user_id=?",
                (user_id,),
            ).fetchone()
        if row is None:
            return self._empty_prefs()
        return {
            "main_model_id": row["main_model_id"],
            "sub_model_id": row["sub_model_id"],
            "vision_model_id": row["vision_model_id"],
        }

    def set_user_model_prefs(
        self,
        user_id: str,
        main_model_id: str | None = None,
        sub_model_id: str | None = None,
        vision_model_id: str | None = None,
    ) -> dict:
        """整体覆盖某用户的模型偏好；None = 跟随默认。视觉槽只接受视觉模型。"""
        for mid in (main_model_id, sub_model_id, vision_model_id):
            if mid is not None and self.model_by_id(mid) is None:
                raise KeyError(mid)
        if self.is_human_user(user_id):
            allowed = {row["model_id"] for row in self.allowed_model_rows(user_id)}
            if any(mid is not None and mid not in allowed for mid in (main_model_id, sub_model_id, vision_model_id)):
                raise PermissionError("模型未对该用户开放，请联系管理员")
        if vision_model_id is not None:
            row = self.model_by_id(vision_model_id)
            if not row["vision"]:
                raise ValueError("视觉智能体只能选择具备视觉能力的模型")
        with self.connect() as db:
            db.execute(
                "INSERT INTO user_model_prefs VALUES (?,?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET "
                "main_model_id=excluded.main_model_id, sub_model_id=excluded.sub_model_id, "
                "vision_model_id=excluded.vision_model_id, updated_at=excluded.updated_at",
                (user_id, main_model_id, sub_model_id, vision_model_id, _now()),
            )
        return self.user_model_prefs(user_id)

    def set_session_model_override(
        self, session_id: str, model_id: str | None
    ) -> None:
        """会话级主模型覆盖；None = 清除覆盖，回到用户偏好/全局默认。"""
        if model_id is not None and self.model_by_id(model_id) is None:
            raise KeyError(model_id)
        record = self.session_by_id(session_id)
        if record is None:
            raise KeyError(session_id)
        if model_id is not None and self.is_human_user(record["user_id"]):
            if model_id not in {row["model_id"] for row in self.allowed_model_rows(record["user_id"])}:
                raise PermissionError("模型未对该用户开放，请联系管理员")
        with self.connect() as db:
            result = db.execute(
                "UPDATE agent_sessions SET model_override_id=? WHERE id=?",
                (model_id, session_id),
            )
        if not result.rowcount:
            raise KeyError(session_id)

    def first_vision_model(self, prefer_provider: str | None = None) -> dict | None:
        """主模型无视觉时的 OCR/看图兜底：优先同 Provider 的视觉模型。"""
        with self.connect() as db:
            rows = db.execute("""
              SELECT m.id AS model_id, m.name AS model, m.max_concurrent_requests, p.id AS provider_id,
                     p.base_url, p.api_key, p.proxy
              FROM provider_models m JOIN providers p ON p.id = m.provider_id
              WHERE m.vision=1 ORDER BY m.created_at
            """).fetchall()
        if not rows:
            return None
        for row in rows:
            if row["provider_id"] == prefer_provider:
                return dict(row)
        return dict(rows[0])

    def seed_providers_from_settings(self, settings) -> bool:
        """显式 Settings 注入的初始化助手；正常入口使用共享配置解析/迁移逻辑。"""
        if self.list_providers():
            return False
        tm = settings.text_model
        if not tm.api_key or "unconfigured" in tm.base_url:
            return False  # 无真实配置，不播种
        pid = self.create_provider("default", tm.base_url, tm.api_key, tm.proxy)["id"]
        mid = self.add_model(pid, tm.name, settings.text_model_vision)["id"]
        vm = settings.vision_model
        if vm is not None:
            if vm.base_url != tm.base_url or vm.api_key != tm.api_key:
                pid_v = self.create_provider(
                    "default-vision", vm.base_url, vm.api_key, vm.proxy
                )["id"]
            else:
                pid_v = pid
            self.add_model(pid_v, vm.name, True)
        self.set_active_model(mid)
        return True

    def import_providers(self, doc: dict) -> dict:
        """粘贴 JSON 批量导入 Provider 与模型；同名 Provider 合并并更新凭据。"""
        created_p = merged_p = created_m = 0
        if not isinstance(doc, dict) or not isinstance(doc.get("providers"), list):
            raise ValueError("JSON 顶层必须是包含 providers 数组的对象")
        for p in doc["providers"]:
            name = str(p.get("name", "")).strip()
            if not name:
                raise ValueError("provider 缺少 name")
            existing = next(
                (x for x in self.list_providers() if x["name"].lower() == name.lower()),
                None,
            )
            if existing is not None:
                pid = existing["id"]
                merged_p += 1
                updates = {
                    k: p[k] for k in ("base_url", "api_key", "proxy")
                    if p.get(k) and str(p[k]).strip() and p[k] != "********"
                }
                if updates:
                    self.update_provider(pid, **updates)
            else:
                pid = self.create_provider(
                    name,
                    str(p.get("base_url", "")),
                    str(p.get("api_key", "")),
                    p.get("proxy"),
                )["id"]
                created_p += 1
            for m in p.get("models", []):
                mname = str(m.get("name", "")).strip()
                if not mname:
                    continue
                limit = validate_limit(m.get("max_concurrent_requests", 0))
                try:
                    self.add_model(pid, mname, bool(m.get("vision", False)), limit, m.get("user_enabled", True))
                    created_m += 1
                except ValueError:
                    if not isinstance(m.get("user_enabled", True), bool):
                        raise
                    if "vision" in m or "max_concurrent_requests" in m or "user_enabled" in m:
                        row = next(
                            (x for x in self.list_providers() if x["id"] == pid), None
                        )
                        hit = next(
                            (x for x in (row["models"] if row else [])
                             if x["name"] == mname), None,
                        )
                        if hit:
                            updates = {}
                            if "vision" in m:
                                updates["vision"] = bool(m["vision"])
                            if "max_concurrent_requests" in m:
                                updates["max_concurrent_requests"] = limit
                            if "user_enabled" in m:
                                updates["user_enabled"] = m["user_enabled"]
                            self.update_model(hit["id"], **updates)
        activated = None
        active = str(doc.get("active", "")).strip()
        if active:
            pname, _, mname = active.partition("/")
            for prov in self.list_providers():
                if prov["name"].lower() == pname.lower():
                    hit = next((x for x in prov["models"] if x["name"] == mname), None)
                    if hit:
                        self.set_active_model(hit["id"])
                        activated = active
                    break
        return {
            "providers_created": created_p, "providers_merged": merged_p,
            "models_created": created_m, "activated": activated,
        }

    # ---- 运行参数覆盖层与注册表状态 ----

    def config(self) -> dict[str, str]:
        with self.connect() as db:
            rows = db.execute("SELECT key,value FROM app_config").fetchall()
        return {row["key"]: row["value"] for row in rows}

    def set_config(self, updates: dict[str, str]) -> None:
        with self.connect() as db:
            for key, value in updates.items():
                db.execute(
                    "INSERT INTO app_config VALUES (?,?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                    (key, value, _now()),
                )

    def issue_token(self, user_id: str) -> str:
        token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        expires = (datetime.now(timezone.utc) + timedelta(days=14)).isoformat()
        with self.connect() as db:
            db.execute("INSERT INTO auth_tokens VALUES (?, ?, ?)", (token_hash, user_id, expires))
        return token

    def user_for_token(self, token: str | None) -> dict | None:
        if not token:
            return None
        digest = hashlib.sha256(token.encode()).hexdigest()
        with self.connect() as db:
            row = db.execute("""
              SELECT users.id, users.username, users.avatar, users.role FROM auth_tokens
              JOIN users ON users.id=auth_tokens.user_id
              WHERE token_hash=? AND expires_at>?
            """, (digest, _now())).fetchone()
        if not row:
            return None
        return {
            "id": row["id"], "username": row["username"], "role": row["role"],
            "avatar_url": "/v1/auth/avatar" if row["avatar"] is not None else None,
        }

    def user_avatar(self, user_id: str) -> tuple[bytes, str] | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT avatar,avatar_mime FROM users WHERE id=?", (user_id,)
            ).fetchone()
        if not row or row["avatar"] is None:
            return None
        return bytes(row["avatar"]), row["avatar_mime"] or "application/octet-stream"

    def set_user_avatar(
        self, user_id: str, content: bytes | None, media_type: str | None = None
    ) -> None:
        with self.connect() as db:
            result = db.execute(
                "UPDATE users SET avatar=?,avatar_mime=? WHERE id=?",
                (content, media_type, user_id),
            )
        if not result.rowcount:
            raise KeyError(user_id)

    def revoke_token(self, token: str | None):
        if token:
            with self.connect() as db:
                db.execute("DELETE FROM auth_tokens WHERE token_hash=?", (
                    hashlib.sha256(token.encode()).hexdigest(),
                ))

    def save_session(self, session_id: str, user_id: str, title: str):
        now = _now()
        with self.connect() as db:
            db.execute(
                "INSERT INTO agent_sessions(id,user_id,title,created_at,updated_at) "
                "VALUES (?,?,?,?,?)",
                (session_id, user_id, title, now, now),
            )

    def sessions(self, user_id: str) -> list[dict]:
        with self.connect() as db:
            rows = db.execute("SELECT * FROM agent_sessions WHERE user_id=? AND purpose='chat' ORDER BY updated_at DESC", (user_id,)).fetchall()
        return [dict(row) for row in rows]

    def session(self, session_id: str, user_id: str) -> dict | None:
        with self.connect() as db:
            row = db.execute("SELECT * FROM agent_sessions WHERE id=? AND user_id=?", (session_id, user_id)).fetchone()
        return dict(row) if row else None

    def session_by_id(self, session_id: str) -> dict | None:
        with self.connect() as db:
            row = db.execute("SELECT * FROM agent_sessions WHERE id=?", (session_id,)).fetchone()
        return dict(row) if row else None

    def rename_session(self, session_id: str, user_id: str, title: str):
        with self.connect() as db:
            result = db.execute("UPDATE agent_sessions SET title=?, updated_at=? WHERE id=? AND user_id=?",
                                (title.strip()[:80] or "未命名会话", _now(), session_id, user_id))
        if not result.rowcount:
            raise KeyError(session_id)

    def clone_session(self, source_id: str, new_id: str, user_id: str, title: str) -> None:
        """复制会话记录：messages（尊重 context_cutoff）、context_summary、session_files 映射、资源挂载。"""
        now = _now()
        with self.connect() as db:
            src = db.execute(
                "SELECT id FROM agent_sessions WHERE id=? AND user_id=?", (source_id, user_id)
            ).fetchone()
            if src is None:
                raise KeyError(source_id)
            db.execute(
                "INSERT INTO agent_sessions(id,user_id,title,created_at,updated_at) VALUES(?,?,?,?,?)",
                (new_id, user_id, title, now, now),
            )
            db.execute(
                "INSERT INTO messages(session_id,role,content,attachments,created_at) "
                "SELECT ?,role,content,attachments,created_at FROM messages "
                "WHERE session_id=? AND id>(SELECT COALESCE(context_cutoff_id,0) FROM agent_sessions WHERE id=?) "
                "ORDER BY id",
                (new_id, source_id, source_id),
            )
            db.execute(
                "UPDATE agent_sessions SET context_summary="
                "(SELECT context_summary FROM agent_sessions WHERE id=?) WHERE id=?",
                (source_id, new_id),
            )
            files = db.execute("SELECT path,created_at FROM session_files WHERE session_id=?", (source_id,)).fetchall()
            db.executemany(
                "INSERT INTO session_files(file_id,session_id,path,created_at) VALUES(?,?,?,?)",
                [("file_" + uuid.uuid4().hex, new_id, row["path"], row["created_at"]) for row in files],
            )
            db.execute(
                "INSERT INTO resource_mounts(session_id,kind,name,created_at) "
                "SELECT ?,kind,name,created_at FROM resource_mounts WHERE session_id=?",
                (new_id, source_id),
            )

    def delete_session(self, session_id: str, user_id: str):
        with self.connect() as db:
            result = db.execute("DELETE FROM agent_sessions WHERE id=? AND user_id=?", (session_id, user_id))
        if not result.rowcount:
            raise KeyError(session_id)

    def add_message(self, session_id: str, role: str, content: str, attachments: str = "[]", *, connection=None):
        with (self.connect() if connection is None else nullcontext(connection)) as db:
            db.execute("INSERT INTO messages(session_id,role,content,attachments,created_at) VALUES(?,?,?,?,?)",
                       (session_id, role, content, attachments, _now()))
            db.execute("UPDATE agent_sessions SET updated_at=? WHERE id=?", (_now(), session_id))

    def messages(self, session_id: str) -> list[dict]:
        with self.connect() as db:
            rows = db.execute("SELECT id,role,content,attachments,created_at FROM messages WHERE session_id=? ORDER BY id", (session_id,)).fetchall()
        return [dict(row) for row in rows]

    def add_tool_event(
        self, session_id: str, agent: str, name: str,
        arguments: str | None = None, result: str | None = None,
        run_id: str | None = None,
    ) -> int:
        """插入一条工具调用事件；返回事件 id（用于 started→completed 关联）。"""
        with self.connect() as db:
            return db.insert_id(
                "INSERT INTO tool_events(session_id,run_id,agent,name,arguments,result,created_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (session_id, run_id, agent, name, arguments, result, _now()),
            )

    def complete_tool_event(self, event_id: int, result: str | None) -> None:
        with self.connect() as db:
            db.execute(
                "UPDATE tool_events SET result=? WHERE id=?", (result, event_id)
            )

    def tool_events(self, session_id: str) -> list[dict]:
        with self.connect() as db:
            rows = db.execute(
                "SELECT id,run_id,agent,name,arguments,result,created_at FROM tool_events "
                "WHERE session_id=? ORDER BY id",
                (session_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def _session_local_path(path: Path, root: Path | None) -> Path:
        if root is None:
            return path
        # Absolute paths on the writer are not portable to another replica.
        relative = path.resolve().relative_to(root.resolve())
        if not relative.parts or relative.parts[0] not in {"workspace", "attachments", "generate"}:
            raise ValueError("Attachment path is outside the portable session roots")
        return relative

    def add_session_file(self, session_id: str, file_id: str, path: Path, *,
                         workspace_root: Path | None = None, connection=None) -> None:
        """Persist an attachment ID with a session-relative path in checkpoint mode."""
        path = self._session_local_path(path, workspace_root)
        with (self.connect() if connection is None else nullcontext(connection)) as db:
            exists = db.execute(
                "SELECT 1 FROM agent_sessions WHERE id=?", (session_id,)
            ).fetchone()
            if exists is None:
                return  # session 不在库中（测试桩场景），跳过持久化
            db.execute(
                "INSERT INTO session_files(file_id,session_id,path,created_at) VALUES(?,?,?,?) "
                "ON CONFLICT(file_id) DO UPDATE SET session_id=excluded.session_id, "
                "path=excluded.path, created_at=excluded.created_at",
                (file_id, session_id, path.as_posix(), _now()),
            )

    def rewrite_session_file_paths(self, session_id: str, source: Path, target: Path | None, *,
                                   workspace_root: Path | None = None, connection=None) -> None:
        """Keep attachment IDs valid after moves; permanently unregister deleted entries."""
        source = self._session_local_path(source, workspace_root)
        target = self._session_local_path(target, workspace_root) if target is not None else None
        with (self.connect() if connection is None else nullcontext(connection)) as db:
            rows = db.execute("SELECT file_id,path FROM session_files WHERE session_id=?", (session_id,)).fetchall()
            for row in rows:
                try:
                    tail = Path(row["path"]).relative_to(source)
                except ValueError:
                    continue
                if target is None:
                    db.execute("DELETE FROM session_files WHERE session_id=? AND file_id=?", (session_id, row["file_id"]))
                else:
                    db.execute("UPDATE session_files SET path=? WHERE session_id=? AND file_id=?",
                               ((target / tail).as_posix(), session_id, row["file_id"]))

    def session_files(self, session_id: str, *, workspace_root: Path | None = None) -> dict[str, Path]:
        """恢复 file_id → Path 映射（重建 SessionState 时用）。失效路径自动剔除。"""
        mapping: dict[str, Path] = {}
        with self.connect() as db:
            rows = db.execute(
                "SELECT file_id,path FROM session_files WHERE session_id=? ORDER BY created_at",
                (session_id,),
            ).fetchall()
        for row in rows:
            p = Path(row["path"])
            if workspace_root is not None:
                raw = row["path"]
                relative = PurePosixPath(raw)
                if (relative.is_absolute() or not relative.parts
                        or relative.parts[0] not in {"workspace", "attachments", "generate"}
                        or ".." in relative.parts or "\\" in raw or ":" in raw):
                    continue  # No fallback to paths on an older replica.
                root = workspace_root.resolve()
                p = root.joinpath(*relative.parts)
                if not p.resolve().is_relative_to(root):
                    continue
            if p.is_file():
                mapping[row["file_id"]] = p
        return mapping

    # ---------- 默认 Skill（管理员下发） ----------

    def upsert_default_skill(self, name: str, content: str) -> None:
        with self.connect() as db:
            db.execute(
                "INSERT INTO default_skills(name,content,updated_at,enabled) VALUES(?,?,?,1) "
                "ON CONFLICT(name) DO UPDATE SET content=excluded.content, updated_at=excluded.updated_at",
                (name, content, _now()),
            )

    def set_default_skill_enabled(self, name: str, enabled: bool) -> None:
        with self.connect() as db:
            db.execute(
                "UPDATE default_skills SET enabled=?, updated_at=? WHERE name=?",
                (1 if enabled else 0, _now(), name),
            )

    def delete_default_skill(self, name: str) -> None:
        with self.connect() as db:
            db.execute("DELETE FROM default_skills WHERE name=?", (name,))

    def default_skills(self, *, enabled_only: bool = False) -> list[dict]:
        query = "SELECT name,content,enabled,updated_at FROM default_skills"
        if enabled_only:
            query += " WHERE enabled=1"
        query += " ORDER BY name"
        with self.connect() as db:
            rows = db.execute(query).fetchall()
        return [dict(row) for row in rows]

    def default_skill(self, name: str) -> str | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT content FROM default_skills WHERE name=?", (name,)
            ).fetchone()
        return row["content"] if row else None

    def context_messages(self, session_id: str) -> tuple[str | None, list[dict]]:
        with self.connect() as db:
            session = db.execute(
                "SELECT context_summary,context_cutoff_id FROM agent_sessions WHERE id=?",
                (session_id,),
            ).fetchone()
            if session is None:
                raise KeyError(session_id)
            rows = db.execute(
                "SELECT id,role,content,attachments,created_at FROM messages "
                "WHERE session_id=? AND id>? ORDER BY id",
                (session_id, session["context_cutoff_id"] or 0),
            ).fetchall()
        return session["context_summary"], [dict(row) for row in rows]

    def save_context_summary(
        self, session_id: str, summary: str, retained_messages: int
    ) -> None:
        with self.connect() as db:
            ids = [
                row["id"] for row in db.execute(
                    "SELECT id FROM messages WHERE session_id=? ORDER BY id",
                    (session_id,),
                ).fetchall()
            ]
            cutoff = ids[-retained_messages - 1] if len(ids) > retained_messages else 0
            db.execute(
                "UPDATE agent_sessions SET context_summary=?,context_cutoff_id=?,updated_at=? "
                "WHERE id=?",
                (summary, cutoff, _now(), session_id),
            )

    def clear_context(self, session_id: str) -> None:
        """截断上下文恢复点：摘要置空、cutoff 推到最新消息（消息记录保留）。"""
        with self.connect() as db:
            db.execute(
                "UPDATE agent_sessions SET context_summary=NULL,"
                "context_cutoff_id=(SELECT COALESCE(MAX(id),0) FROM messages WHERE session_id=?),"
                "updated_at=? WHERE id=?",
                (session_id, _now(), session_id),
            )

    def clear_chat(self, session_id: str) -> int:
        """删除全部消息记录与工具事件并重置上下文（等价于干净副本）。返回删除消息数。"""
        with self.connect() as db:
            cur = db.execute("DELETE FROM messages WHERE session_id=?", (session_id,))
            db.execute("DELETE FROM tool_events WHERE session_id=?", (session_id,))
            db.execute(
                "UPDATE agent_sessions SET context_summary=NULL,context_cutoff_id=0,updated_at=? WHERE id=?",
                (_now(), session_id),
            )
            return cur.rowcount

    def resource_mounts(self, session_id: str) -> dict[str, set[str]]:
        with self.connect() as db:
            rows = db.execute(
                "SELECT kind,name FROM resource_mounts WHERE session_id=?",
                (session_id,),
            ).fetchall()
        result: dict[str, set[str]] = {"skills": set()}
        for row in rows:
            result.setdefault(row["kind"], set()).add(row["name"])
        return result

    def set_resource_mount(
        self, session_id: str, kind: str, name: str, mounted: bool
    ) -> None:
        with self.connect() as db:
            if mounted:
                db.execute(
                    "INSERT INTO resource_mounts VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(session_id,kind,name) DO UPDATE SET created_at=excluded.created_at",
                    (session_id, kind, name, _now()),
                )
            else:
                db.execute(
                    "DELETE FROM resource_mounts WHERE session_id=? AND kind=? AND name=?",
                    (session_id, kind, name),
                )
