"""受限文件子 Agent：替主 Agent 承担大文件检索、阅读和局部编辑。"""

from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from typing import Callable

from umeko.cancellation import OperationCancelled
from umeko.config import Settings
from umeko.images import ImageInputError, image_message_parts, validate_image
from umeko.llm import LLMClient, message_text
from umeko.prompts.vision import (
    IMAGE_REASONING_DESCRIPTION, IMAGE_REASONING_PROMPT_DESCRIPTION, image_input_guidance,
)
from umeko.session import Session
from umeko.tool_catalog import canonical_tool_name
from umeko.skills import Skill, build_file_tools, resolve_readable_path

logger = logging.getLogger(__name__)

MAX_SUBAGENT_RESULT_CHARS = 6000
SUBAGENT_TOOL_NAMES = {
    "read_document",
    "list_dir",
    "find_files",
    "grep_files",
    "write_file",
    "replace_in_file",
    "read_image",
    "run_command",
    "image_reasoning",
    "archive_tool",
    "file_operate",
    "fetch_url",
}

SUBAGENT_SYSTEM = """你是主 Agent 启动的文件处理子 Agent，只完成收到的单个任务。
你可以查找、搜索、读取和编辑文件；图像能力以本次工具列表为准。
普通图像理解按主 Agent 转交的用户要求执行，不以 Skill 为前提。
专业质检的检查标准与执行流程必须来自主 Agent 交给你的 Skill，禁止自行臆造。不能修改 Agent 配置、任意
加载 Skill，也不能创建其他子 Agent。需要理解目录结构时先用 list_dir 查看固定两级 tree；其他文件任务先用
find_files/grep_files 缩小范围，再读取必要文件；大文件只提炼
与任务相关的内容，避免在最终结果中复述全文。你的上下文在汇报后即销毁，
因此 read_document/grep_files 遇到大文件或超大结果时可用 force_read=true 强制全读，
读完后自行提炼要点。写文件前先读取并确认依据。
文件整理用 file_operate（cp/mv/rm/mkdir），target 为完整目标路径；默认不覆盖。
目录复制与递归删除需 recursive=true，只在任务需要时删除，不得越出安全目录。
HTTP/HTTPS 资料用 fetch_url 读取；图片链接先用 mode="download" 取得实际本地路径，再交给 image_reasoning，不把 URL 或网页正文当作图片。
最终返回给主 Agent 的报告应简洁、可执行，必须包含关键发现、涉及路径、已做修改和未解决问题，
通常控制在 2000 个中文字符以内。"""

_SERVER_SESSION_PATH_POLICY = """

[Server Session 文件策略]
你只能访问当前 Session 的 `workspace/`、`attachments/` 和 `generate/` 节点。
调用文件工具和汇报结果时必须使用 Session 相对路径，例如 `workspace/notes.md`；禁止请求、
猜测、复述或输出服务器绝对路径。`.` 仅表示当前 Session 的可读节点。
"""


class _SubAgentImages:
    def __init__(self, enabled: bool):
        self.enabled = enabled
        self.paths: list[Path] = []

    def add(self, path: str) -> str:
        if not self.enabled:
            return "错误：子 Agent 的主模型未开启图像输入。"
        try:
            image = validate_image(path)
        except ValueError as exc:
            return f"错误：{exc}"
        self.paths.append(image)
        return f"已读取图片 {image}，内容将在下一步对你可见。"

    def take(self) -> list[Path]:
        paths, self.paths = self.paths, []
        return paths


class FileSubAgent:
    """一个 MainAgent 只持有一个实例；同一时刻只执行一个文件任务。"""

    def __init__(
        self,
        settings: Settings,
        session: Session,
        *,
        readable_root: Path | None = None,
        readable_roots: list[Path] | tuple[Path, ...] | None = None,
        command_runner=None,
        should_cancel: Callable[[], bool] | None = None,
        on_event: Callable[[str, dict], None] | None = None,
        file_operator: Callable | None = None,
        allowed_tools: frozenset[str] | None = None,
        tool_authorizer: Callable[[str], bool] | None = None,
    ):
        sub_config = settings.sub_model or settings.text_model
        sub_vision = (
            settings.sub_model_vision
            if settings.sub_model is not None
            else settings.text_model_vision
        )
        self._llm = LLMClient(sub_config)
        self._vision = sub_vision
        self._images = _SubAgentImages(self._vision)
        self._readable_root = readable_root
        self._tool_authorizer = tool_authorizer
        self._readable_roots = tuple(readable_roots or ())
        self._max_tool_iterations = settings.max_subagent_tool_iterations
        self._system_prompt = SUBAGENT_SYSTEM + (
            _SERVER_SESSION_PATH_POLICY if readable_root is not None else ""
        )
        image_config = settings.vision_model or (sub_config if self._vision else None)
        self._image_reasoning_llm = LLMClient(image_config) if image_config is not None else None
        vision_llm = (
            None
            if settings.vision_model is None
            else LLMClient(settings.vision_model)
        )
        self._vision_llm = vision_llm
        skills = build_file_tools(
            session,
            self._images,
            vision_llm=vision_llm,
            command_runner=command_runner,
            readable_root=readable_root,
            readable_roots=readable_roots,
            should_cancel=should_cancel,
            allow_force_read=True,
            file_operator=file_operator,
            download_config=settings.download,
        )
        self._skills = {
            skill.name: skill
            for skill in skills
            if skill.name in SUBAGENT_TOOL_NAMES
            and (skill.name != "read_image" or self._vision)
        }
        if self._image_reasoning_llm is not None:
            self._skills["image_reasoning"] = Skill(
                name="image_reasoning",
                description=IMAGE_REASONING_DESCRIPTION,
                parameters={
                    "type": "object",
                    "properties": {
                        "prompt": {
                            "type": "string",
                            "description": IMAGE_REASONING_PROMPT_DESCRIPTION,
                        },
                        "image_paths": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "当前 Session 中要分析的一张或多张图片路径",
                        },
                    },
                    "required": ["prompt", "image_paths"],
                },
                handler=self._image_reasoning,
            )
        self._should_cancel = should_cancel
        if allowed_tools is not None:
            allowed_tools = frozenset(canonical_tool_name(name) for name in allowed_tools)
            self._skills = {name: skill for name, skill in self._skills.items() if name in allowed_tools}
            self._system_prompt += "\n只调用本轮实际提供的工具；工具未开放时说明限制，不绕过权限。"
        self._on_event = on_event
        self._run_lock = threading.Lock()

    def _image_reasoning(
        self,
        prompt: str,
        image_paths: list[str] | None = None,
    ) -> str:
        if self._image_reasoning_llm is None:
            return "错误：当前会话没有配置视觉模型。"
        if not (prompt or "").strip():
            return "错误：image_reasoning 的 prompt 不能为空。"
        if not image_paths:
            return "错误：image_reasoning 至少需要一张图片。"
        images: list[Path] = []
        errors: list[str] = []
        for raw in image_paths or []:
            try:
                safe_path = resolve_readable_path(
                    raw, self._readable_root, self._readable_roots
                )
                images.append(validate_image(safe_path))
            except ValueError as exc:
                errors.append(f"{raw}：{exc}")
        if errors:
            return "错误：以下图片不可用：\n" + "\n".join(errors)
        output_chars = 0
        reasoning_chars = 0

        def output_delta(text: str) -> None:
            nonlocal output_chars
            output_chars += len(text)
            self._emit(
                "tool.progress",
                name="image_reasoning",
                message=f"视觉模型输出中 · {output_chars} 字符",
                output_delta=text,
            )

        def reasoning_delta(text: str) -> None:
            nonlocal reasoning_chars
            reasoning_chars += len(text)
            self._emit(
                "tool.progress",
                name="image_reasoning",
                message=f"视觉模型推理中 · {reasoning_chars} 字符",
                reasoning_delta=text,
            )

        try:
            return self._image_reasoning_llm.chat_with_images_stream(
                [{"role": "user", "content": prompt.strip()}],
                images,
                on_delta=output_delta,
                on_reasoning=reasoning_delta,
                should_cancel=self._should_cancel,
            )
        except ImageInputError as exc:
            return f"错误：图片预处理失败：{exc}"

    @property
    def tool_names(self) -> set[str]:
        return set(self._skills)

    def close(self) -> None:
        self._llm.close()
        if self._image_reasoning_llm is not None:
            self._image_reasoning_llm.close()
        if self._vision_llm is not None:
            self._vision_llm.close()

    def run(self, task: str, *, allowed_tools: set[str] | None = None) -> str:
        task = (task or "").strip()
        if not task:
            return "错误：子 Agent 任务不能为空。"
        if not self._run_lock.acquire(blocking=False):
            return "错误：已有一个子 Agent 正在工作，请等待其完成。"
        self._emit("started", task=task)
        try:
            allowed = set(self._skills) if allowed_tools is None else (
                {canonical_tool_name(name) for name in allowed_tools} & set(self._skills)
            )
            tools = [
                self._skills[name].to_openai_tool()
                for name in self._skills
                if name in allowed
            ]
            messages = [
                {"role": "system", "content": self._system_prompt + image_input_guidance(
                    native_vision=self._vision and "read_image" in allowed,
                    reasoning_available="image_reasoning" in allowed,
                    model_label="子模型",
                )},
                {"role": "user", "content": task},
            ]
            override = None
            tool_call_count = 0
            for _ in range(self._max_tool_iterations):
                if self._cancelled():
                    return self._finish("子 Agent 已停止。", status="cancelled")
                request_messages = messages if override is None else messages[:-1] + [override]
                override = None
                msg = self._llm.chat_with_tools_stream(
                    request_messages,
                    tools,
                    on_delta=lambda text: self._emit("delta", text=text),
                    on_tick=lambda text: self._emit("usage", chars=len(text)),
                    on_reasoning=lambda text: self._emit("reasoning.delta", text=text),
                    should_cancel=self._should_cancel,
                )
                if not msg.tool_calls:
                    return self._finish(message_text(msg) or "子 Agent 已完成，但没有返回摘要。")

                messages.append(self._assistant_message(msg))
                tool_call_count += len(msg.tool_calls)
                for call in msg.tool_calls:
                    name = call.function.name
                    self._emit("tool.started", name=name, arguments=call.function.arguments)
                    result = self._execute(
                        name, call.function.arguments, allowed_tools=allowed
                    )
                    self._emit("tool.completed", name=name, result=result)
                    messages.append(
                        {"role": "tool", "tool_call_id": call.id, "content": result}
                    )
                    if self._cancelled():
                        return self._finish("子 Agent 已停止。", status="cancelled")

                pending = self._images.take()
                if pending:
                    note = f"[系统] 以下是 read_image 读取的 {len(pending)} 张图片："
                    messages.append({"role": "user", "content": note})
                    override = {
                        "role": "user",
                        "content": [{"type": "text", "text": note}] + image_message_parts(pending),
                    }
            return self._finish(
                f"子 Agent 在 {self._max_tool_iterations} 个工具回合后仍未完成"
                f"（累计 {tool_call_count} 次工具调用），已停止并交回主 Agent。"
                "可在 .env 中提高 MAX_SUBAGENT_TOOL_ITERATIONS。",
                status="failed",
            )
        except OperationCancelled:
            return self._finish("子 Agent 已停止。", status="cancelled")
        except Exception as exc:
            logger.exception("文件子 Agent 执行失败")
            self._emit("failed", error=str(exc))
            return f"错误：子 Agent 执行失败：{exc}"
        finally:
            self._run_lock.release()

    def _finish(self, result: str, status: str = "completed") -> str:
        if len(result) > MAX_SUBAGENT_RESULT_CHARS:
            result = (
                result[:MAX_SUBAGENT_RESULT_CHARS]
                + "\n…（子 Agent 结果过长，已截断以保护主 Agent 上下文）"
            )
        self._emit(status, result=result)
        return result

    def _cancelled(self) -> bool:
        return bool(self._should_cancel and self._should_cancel())

    def _emit(self, event: str, **data) -> None:
        if self._on_event is None:
            return
        try:
            self._on_event(event, data)
        except Exception:
            logger.exception("子 Agent 界面事件回调失败：%s", event)

    @staticmethod
    def _assistant_message(msg) -> dict:
        message = {
            "role": "assistant",
            "content": msg.content or "",
            "tool_calls": [call.model_dump() for call in msg.tool_calls],
        }
        reasoning = getattr(msg, "reasoning_content", None)
        if reasoning:
            message["reasoning_content"] = reasoning
        return message

    def _execute(
        self,
        name: str,
        arguments_json: str,
        *,
        allowed_tools: set[str] | None = None,
    ) -> str:
        name = canonical_tool_name(name)
        if self._tool_authorizer is not None and not self._tool_authorizer(name):
            return f"错误：当前没有使用工具 {name} 的权限，请联系管理员。"
        if allowed_tools is not None and name not in {canonical_tool_name(tool) for tool in allowed_tools}:
            return f"错误：本次子 Agent 任务无权使用工具 {name}"
        skill = self._skills.get(name)
        if skill is None:
            return f"错误：子 Agent 无权使用工具 {name}"
        try:
            arguments = json.loads(arguments_json or "{}")
        except json.JSONDecodeError:
            return f"错误：工具参数不是合法 JSON：{arguments_json[:100]}"
        try:
            return skill.handler(**arguments)
        except OperationCancelled:
            raise
        except Exception as exc:
            logger.exception("子 Agent 工具 %s 执行异常", name)
            return f"错误：工具执行失败：{exc}"
