"""Path-compatible experimental file tools over an authoritative database workspace."""
from __future__ import annotations

from dataclasses import replace
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from ..cancellation import raise_if_cancelled
from ..host.virtual_workspace import (
    ROOTS, WorkspaceConflict, capture_projection, check_path,
)
from .file_tools import (
    _DOC_WARN_BYTES, _MAX_DOC_BYTES, _format_file_size, _head_by_tokens, build_file_tools,
)

READ = frozenset({"read_document", "list_dir", "find_files", "grep_files"})
WRITE = frozenset({"file_operate", "fetch_url"})
DIRECT = frozenset({"read_document", "write_file", "replace_in_file"})


def _templates(root, should_cancel=None, allow_force_read=False):
    # Unrelated tools are used only to obtain the shared file tool definitions;
    # none of their handlers are exposed by the virtual workspace.
    projection = SimpleNamespace(output_dir=root / "generate",
                                 create_skill=lambda **_: None, list_skill_packs=None, use_skill=None)
    return {tool.name: tool for tool in build_file_tools(
        projection, None, readable_root=root,
        readable_roots=tuple(root / name for name in ROOTS),
        should_cancel=should_cancel, allow_force_read=allow_force_read)
        if tool.name in READ | WRITE | DIRECT}


def _load(root, snapshot):
    for name, body in sorted(snapshot.entries.items(), key=lambda pair: pair[0].count("/")):
        path = root.joinpath(*check_path(name).split("/"))
        if body is None:
            path.mkdir(exist_ok=False)
        else:
            path.write_bytes(body)


def _native(name, args, snapshot, workspace, should_cancel, allow_force_read):
    path = check_path(args["path"], root_ok=False)
    existing = snapshot.entries.get(path)
    if name == "read_document":
        if args.get("force_read") and not allow_force_read:
            return "错误：force_read 仅限子 Agent 使用。"
        if existing is None:
            return f"错误：文件不存在：{path}"
        if len(existing) > _MAX_DOC_BYTES:
            return f"错误：文件超过 200KB，请精简后再试：{path}"
        text = existing.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
        if not args.get("force_read") and len(existing) > _DOC_WARN_BYTES:
            return (f"警告：文件 {path} 大小为 {_format_file_size(len(existing))}，"
                    f"仅返回开头预览：\n{_head_by_tokens(text)}\n…\n"
                    "请使用 grep_files 或 delegate_task 提取需要的信息。")
        return text

    if not path.startswith("generate/"):
        return "错误：文本写入与替换仅允许 generate/ 下的文件"
    if path in snapshot.entries and existing is None:
        return f"错误：目标是目录：{path}"
    if name == "replace_in_file":
        if existing is None:
            return f"错误：文件不存在：{path}"
        text = existing.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
        before, after = args["old_text"], args["new_text"]
        if not isinstance(before, str) or not before or not isinstance(after, str):
            raise ValueError("替换文本参数无效")
        count = text.count(before)
        if count == 0 or count > 1 and not args.get("replace_all"):
            return f"错误：待替换文本匹配 {count} 处，请检查原文或指定全部替换"
        content = text.replace(before, after, -1 if args.get("replace_all") else 1)
    else:
        content = args["content"]
        if not isinstance(content, str):
            raise ValueError("文件内容必须是字符串")
    entries = dict(snapshot.entries)
    levels = path.split("/")
    for i in range(1, len(levels)):
        entries.setdefault("/".join(levels[:i]), None)
    entries[path] = content.replace("\n", os.linesep).encode("utf-8")
    raise_if_cancelled(should_cancel)
    workspace.commit(snapshot, entries)
    if name == "write_file":
        return f"文件已写入（{len(content)} 字符）：{path}"
    return f"已在 {path} 中完成 {count if args.get('replace_all') else 1} 处替换。"

def build_virtual_file_tools(workspace, *, should_cancel=None, allow_force_read=False):
    """Return a drop-in tool subset. Calling this does not change the default Agent."""
    templates = _templates(Path.cwd(), should_cancel, allow_force_read)

    def bind(name, parameters):
        def run(**args):
            try:
                raise_if_cancelled(should_cancel)
                if set(args).difference(parameters["properties"]):
                    raise ValueError("文件工具参数无效")
                if not set(parameters.get("required", ())).issubset(args):
                    raise ValueError("缺少文件工具必填参数")
                for key in ("path", "target", "directory"):
                    if key not in args:
                        continue
                    path = args[key]
                    if not isinstance(path, str):
                        raise ValueError("路径必须是字符串")
                    if key == "directory" and path == "." or key in {"target", "path"} and not path and name in {"fetch_url", "grep_files", "file_operate"}:
                        continue
                    if name in {"write_file", "replace_in_file"} and path.split("/", 1)[0] not in ROOTS:
                        path = "generate/" + path
                    check_path(path)
                    args[key] = path
                snapshot = workspace.snapshot()
                raise_if_cancelled(should_cancel)
                if name in DIRECT:
                    return _native(name, args, snapshot, workspace, should_cancel, allow_force_read)
                with TemporaryDirectory(prefix="umeko-vfs-") as temporary:
                    root = Path(temporary).resolve()
                    _load(root, snapshot)
                    tool = _templates(root, should_cancel, allow_force_read)[name]
                    result = tool.handler(**args)
                    if name in WRITE and not result.startswith("错误："):
                        entries = capture_projection(root, should_cancel)
                        raise_if_cancelled(should_cancel)
                        workspace.commit(snapshot, entries)
                    return result.replace(str(root), "<虚拟工作区>").replace(root.as_posix(), "<虚拟工作区>")
            except UnicodeError:
                return "错误：文件不是有效的 UTF-8 文本"
            except (ValueError, WorkspaceConflict) as exc:
                return f"错误：{exc}"
            except OSError:
                return "错误：虚拟工作区文件或存储操作失败"
        return run

    return [replace(tool, description=tool.description.replace("本地文本文件", "工作区文本文件"),
                    handler=bind(name, tool.parameters)) for name, tool in templates.items()]
