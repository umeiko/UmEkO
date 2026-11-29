from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from umeko.config import Settings
from umeko.llm import LLMClient
from umeko.skillpacks import parse_skill_pack_text, skill_packs_dir
from umeko.skill_layout import entry_path
from umeko.skill_security import guard_skill_write

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


@dataclass
class SkillResult:
    ok: bool
    path: Path | None = None
    error: str = ""
    rounds: int = 0


class SkillAgent:
    """自然语言需求 → Session 级提示词型 Skill 文件。"""

    def __init__(self, settings: Settings, directory: str | Path | None = None):
        self._llm = LLMClient(settings.sub_model or settings.text_model)
        self._directory = (
            Path(directory).resolve() if directory is not None else skill_packs_dir()
        )

    def create(self, name: str, description: str, should_cancel=None) -> SkillResult:
        name = name.strip().lower()
        if not _NAME_RE.match(name):
            return SkillResult(False, error="Skill 名称只能含小写字母、数字、下划线或连字符")
        target = entry_path(self._directory, name, create=True)
        if target.exists():
            return SkillResult(False, error=f"Skill {name!r} 已存在")
        try:
            guard_skill_write(target)
        except ValueError as exc:
            return SkillResult(False, error=str(exc))
        previous = ""
        feedback = ""
        for round_no in range(1, 4):
            user = (
                f"Skill 名称必须是 {name!r}。\n用户需求：\n{description}"
                if not previous else
                f"修复下面的 Skill 文档。问题：{feedback}\n原文：\n{previous}"
            )
            raw = self._llm.chat([
                {"role": "system", "content": (
                    "你是 Agent Skill 设计师。生成提示词型 Skill 的完整 Markdown。"
                    "必须以 --- front matter 开始和结束，包含 name 与 description；"
                    "正文写清触发条件、执行步骤、限制和完成标准。只输出文件内容。"
                )},
                {"role": "user", "content": user},
            ], should_cancel=should_cancel)
            match = re.search(r"```(?:markdown|md)?\s*\n(.*?)```", raw, re.DOTALL)
            content = (match.group(1) if match else raw).strip() + "\n"
            parsed = parse_skill_pack_text(content)
            if parsed is not None and parsed.name == name:
                guard_skill_write(target)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
                return SkillResult(True, target, rounds=round_no)
            previous = content
            feedback = "front matter 无效，或 name 与指定名称不一致"
        return SkillResult(False, error=feedback, rounds=3)
