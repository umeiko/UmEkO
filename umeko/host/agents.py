"""Persistent agent definitions over one shared runtime and skill catalogue."""
from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone
from urllib.parse import urlsplit

from umeko import __version__
from umeko.skillpacks import parse_skill_pack_text


class AgentSlugConflict(ValueError):
    """Another agent already owns this access path."""


def normalize_group(name):
    if not isinstance(name, str) or len(name.strip()) > 80 or any(ord(char) < 32 for char in name):
        raise ValueError("分组名称须为 0–80 个字符，且不能包含控制字符")
    return name.strip()


class AgentRegistry:
    def __init__(self, store):
        self.store = store
        with store.connect() as db:
            db.lock_schema()
            db.execute("""CREATE TABLE IF NOT EXISTS agent_definitions (
                id TEXT PRIMARY KEY, slug TEXT UNIQUE NOT NULL, name TEXT NOT NULL,
                enabled INTEGER NOT NULL, definition_json TEXT NOT NULL,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")

    @staticmethod
    def _view(row):
        value = json.loads(row["definition_json"])
        value.setdefault("default_vision_model_id", None)
        value.setdefault("disclosed_model_ids", None)
        value.setdefault("group_name", "")
        return {**value, "id": row["id"],
                "created_at": row["created_at"], "updated_at": row["updated_at"]}

    def list(self):
        with self.store.connect() as db:
            return [self._view(row) for row in db.execute("SELECT * FROM agent_definitions ORDER BY created_at,id")]

    def get(self, agent_id):
        with self.store.connect() as db:
            row = db.execute("SELECT * FROM agent_definitions WHERE id=?", (agent_id,)).fetchone()
        if row is None:
            raise KeyError("智能体不存在")
        return self._view(row)

    def by_slug(self, slug):
        with self.store.connect() as db:
            row = db.execute("SELECT * FROM agent_definitions WHERE slug=?", (slug,)).fetchone()
        if row is None or not row["enabled"]:
            raise KeyError("智能体不存在或已停用")
        return self._view(row)

    def save(self, value, agent_id=None):
        value = dict(value)
        slug = value.get("slug", "")
        if not isinstance(slug, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", slug):
            raise ValueError("访问路径须为 1–63 位小写字母、数字或连字符")
        for key, label in [("name", "名称"), ("description", "介绍"), ("version", "版本")]:
            text = value.get(key, __version__ if key == "version" else "")
            if not isinstance(text, str) or not text.strip():
                raise ValueError("请填写智能体" + label)
            value[key] = text.strip()
        value.setdefault("system_prompt", "")
        value.setdefault("default_model_id", None)
        value.setdefault("default_vision_model_id", None)
        value.setdefault("disclosed_model_ids", None)
        value.setdefault("skill_names", [])
        value.setdefault("enabled", True)
        if not isinstance(value["system_prompt"], str) or len(value["system_prompt"]) > 100_000:
            raise ValueError("工作指引须为文本，最多 100000 字符")
        if type(value["enabled"]) is not bool:
            raise ValueError("enabled 须为布尔值")
        names = value["skill_names"]
        available = {item["name"] for item in self.store.default_skills() if parse_skill_pack_text(item["content"])}
        if not isinstance(names, list) or any(not isinstance(name, str) or name not in available for name in names):
            raise ValueError("所选技能不存在或格式无效，请从默认 Skill 中选择")
        if len(names) != len(set(names)):
            raise ValueError("技能不能重复选择")
        model_ids = value["disclosed_model_ids"]
        if model_ids is not None:
            if (not isinstance(model_ids, list) or any(not isinstance(mid, str) or self.store.model_by_id(mid) is None for mid in model_ids)):
                raise ValueError("所选披露模型不存在，请从当前模型列表中选择")
            if len(model_ids) != len(set(model_ids)):
                raise ValueError("披露模型不能重复选择")
        if value["default_model_id"] and self.store.model_by_id(value["default_model_id"]) is None:
            raise ValueError("默认模型不存在")
        if value["default_vision_model_id"]:
            vision = self.store.model_by_id(value["default_vision_model_id"])
            if vision is None:
                raise ValueError("默认视觉模型不存在")
            if not vision["vision"]:
                raise ValueError("默认视觉模型须具备视觉能力，请先在 Provider / Model 中标记")
        for key in ("documentationUrl", "iconUrl"):
            if not value.get(key):
                value.pop(key, None)
            else:
                self._url(value[key], key)
        if value.get("provider"):
            provider = value["provider"]
            if not isinstance(provider, dict) or not isinstance(provider.get("organization"), str) or not provider["organization"].strip():
                raise ValueError("提供方须填写名称和网址")
            if set(provider) - {"organization", "url"}:
                raise ValueError("提供方只支持 organization 和 url 字段")
            self._url(provider.get("url"), "提供方网址")
            value["provider"] = {"organization": provider["organization"].strip(), "url": provider["url"]}
        else:
            value.pop("provider", None)
        if agent_id and self.get(agent_id)["slug"] != slug:
            raise ValueError("已有智能体的访问路径不能修改，避免调用方入口失效")
        stamp = datetime.now(timezone.utc).isoformat()
        agent_id = agent_id or "agt_" + uuid.uuid4().hex
        # Store only the definition, never IDs or timestamps supplied by a client.
        allowed = {"slug", "name", "description", "version", "system_prompt", "default_model_id",
                   "default_vision_model_id", "disclosed_model_ids", "skill_names", "enabled",
                   "documentationUrl", "iconUrl", "provider", "group_name"}
        value = {key: val for key, val in value.items() if key in allowed}
        if "group_name" in value:
            value["group_name"] = normalize_group(value["group_name"])
        with self.store.connect() as db:
            db.begin_write()
            if "group_name" not in value:
                existing = db.execute("SELECT * FROM agent_definitions WHERE id=?", (agent_id,)).fetchone()
                value["group_name"] = self._view(existing)["group_name"] if existing else ""
            conflict = db.execute("SELECT id FROM agent_definitions WHERE slug=? AND id<>?", (slug, agent_id)).fetchone()
            if conflict:
                raise AgentSlugConflict("访问路径已被其他智能体使用")
            db.execute("INSERT INTO agent_definitions VALUES(?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
                       "name=excluded.name,enabled=excluded.enabled,definition_json=excluded.definition_json,updated_at=excluded.updated_at",
                       (agent_id, slug, value["name"], int(value["enabled"]), json.dumps(value, ensure_ascii=False), stamp, stamp))
        return self.get(agent_id)

    def set_group_models(self, group_name, updates):
        group_name = normalize_group(group_name)
        if not updates or set(updates) - {"default_model_id", "default_vision_model_id"}:
            raise ValueError("请选择需要更新的模型")
        stamp = datetime.now(timezone.utc).isoformat()
        with self.store.connect() as db:
            db.begin_write()
            for field, model_id in updates.items():
                if model_id is None:
                    continue
                model = db.execute("SELECT vision FROM provider_models WHERE id=?", (model_id,)).fetchone()
                if model is None:
                    raise ValueError("所选模型不存在")
                if field == "default_vision_model_id" and not model["vision"]:
                    raise ValueError("默认视觉模型须具备视觉能力")
            members = []
            for row in db.execute("SELECT id,definition_json FROM agent_definitions"):
                definition = json.loads(row["definition_json"])
                if definition.get("group_name", "") == group_name:
                    definition.update(updates)
                    members.append((json.dumps(definition, ensure_ascii=False), stamp, row["id"]))
            db.executemany("UPDATE agent_definitions SET definition_json=?,updated_at=? WHERE id=?", members)
        return len(members)

    def dispatched(self, definition):
        selected = set(definition["skill_names"])
        return [item for item in self.store.default_skills(enabled_only=True)
                if item["name"] in selected and parse_skill_pack_text(item["content"])]

    def snapshot(self, definition):
        return {**definition, "dispatched_skills": self.dispatched(definition)}

    def disclosed_models(self, definition=None):
        definition = definition or {}
        active = self.store.active_model()
        default = definition.get("default_model_id") or (active["model_id"] if active else None)
        selection = definition.get("disclosed_model_ids")
        allowed = None if selection is None else set(selection) | {default}
        models = [{"id": m["id"], "name": m["name"], "vision": m["vision"], "provider": p["name"]}
                  for p in self.store.list_providers() for m in p["models"]
                  if allowed is None or m["id"] in allowed]
        visible = {m["id"] for m in models}
        vision = definition.get("default_vision_model_id")
        return {"default_model_id": default if default in visible else None,
                "default_vision_model_id": vision if vision in visible else None, "models": models}

    def allows_model(self, definition, model_id):
        return any(m["id"] == model_id for m in self.disclosed_models(definition)["models"])

    def delete(self, agent_id):
        with self.store.connect() as db:
            db.begin_write()
            if db.execute("SELECT 1 FROM agent_definitions WHERE id=?", (agent_id,)).fetchone() is None:
                raise KeyError("智能体不存在")
            if db.execute("SELECT 1 FROM service_tasks WHERE agent_id=? LIMIT 1", (agent_id,)).fetchone():
                raise ValueError("该智能体仍有保留任务，请先停用，待任务到期清理后再删除")
            db.execute("DELETE FROM agent_definitions WHERE id=?", (agent_id,))

    @staticmethod
    def _url(value, label):
        if isinstance(value, str):
            try:
                parsed = urlsplit(value)
                if parsed.scheme in {"http", "https"} and parsed.hostname:
                    return
            except ValueError:
                pass
        raise ValueError(label + "须为完整 HTTP / HTTPS 地址")
