"""Map extracted Word paragraphs to images, or prepare one temporary view for visual review."""
from __future__ import annotations

import json
from itertools import chain, pairwise
from pathlib import Path
import re
import stat
import sys
import tempfile
from urllib.parse import unquote
import warnings
import xml.etree.ElementTree as ET

from PIL import Image, ImageOps

from image_spec import FORMATS, MAX_HEADER_INPUT_BYTES, bounded_input

SKILL_SCRIPT = {
    "description": "按正文顺序定位解包后 DOCX 的图片引用，或为截图复核生成会话内最近邻放大视图。",
    "usage": "传 docx_dir（含 word/）和可选 start，或传 image_path、scale 和可选 box。用完仅删除返回的临时 view。",
    "input_schema": {
        "type": "object",
        "oneOf": [
            {
                "required": ["docx_dir"], "additionalProperties": False,
                "properties": {
                    "docx_dir": {"type": "string", "minLength": 1},
                    "start": {"type": "integer", "minimum": 1},
                },
            },
            {
                "required": ["image_path", "scale"], "additionalProperties": False,
                "properties": {
                    "image_path": {"type": "string", "minLength": 1},
                    "scale": {"type": "integer", "minimum": 3, "maximum": 5},
                    "box": {
                        "type": "array", "minItems": 4, "maxItems": 4,
                        "items": {"type": "integer", "minimum": 0},
                        "description": "原图方向校正后的像素坐标 [左,上,右,下]，不含右和下边界",
                    },
                },
            },
        ],
    },
    "outputs": ["paragraphs（段号与有序 items）、next_start，或 view（工作区临时路径）。无交付文件。"],
    "example_args": {"docx_dir": "workspace/guide"},
}

WORD = {
    "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
    "http://purl.oclc.org/ooxml/wordprocessingml/main",
}
PARAGRAPH_TAGS = {f"{{{ns}}}p" for ns in WORD}
BODY_TAGS = {f"{{{ns}}}body" for ns in WORD}
MAX_XML = 12 * 1024 * 1024
PAGE_CHARS = 8000
FIGURE_CUE = re.compile(r"如下图|见下图|如图所示|as shown below", re.I)


def xml_part(root: Path, relative: str) -> ET.Element:
    path, size = bounded_input(root, relative)
    if size > MAX_XML:
        raise ValueError("Word XML 超出 12 MiB，请按章节提供")
    data = path.read_text(encoding="utf-8-sig")
    if "<!DOCTYPE" in data or "<!ENTITY" in data or "\x00" in data:
        raise ValueError("不支持 XML 外部声明或非 UTF-8 内容")
    return ET.fromstring(data)


def local(name: str) -> str:
    return name.rsplit("}", 1)[-1]


def image_ref(node, placement, links, root, folder):
    attrs = {local(k): v for k, v in node.attrib.items()}
    rid = attrs.get("embed") or attrs.get("id") or attrs.get("link", "")
    ref = {"id": rid, "placement": placement}
    rel = links.get(rid, {})
    target = unquote(rel.get("Target", ""))
    if target.startswith("/word/"):
        target = target[len("/word/"):]
    if rel.get("TargetMode") == "External" or not re.fullmatch(r"media/[^/\\:\x00]+", target):
        ref["warning"] = "WARN 外链、未解析或非内嵌媒体引用，未取图"
    else:
        relative = f"{folder}/word/{target}"
        try:
            path, _ = bounded_input(root, relative)
        except (OSError, ValueError):
            ref["warning"] = "WARN 对应媒体缺失或不能安全读取"
        else:
            ref["image"] = path.relative_to(root).as_posix()
            if path.suffix.lower() in {".emf", ".wmf"}:
                ref["warning"] = "WARN 矢量图需转换后核对"
    return ref


def tokens(node, placement="inline"):
    """Walk runs in document order, preserving references inside the same paragraph."""
    tag = local(node.tag)
    if tag in {"del", "moveFrom"}:
        return
    if tag == "AlternateContent":
        # A compatibility fallback may duplicate the modern drawing.
        children = list(node)
        choice = next((c for c in children if any(local(e.tag) in {"blip", "imagedata"} for e in c.iter())), None)
        if choice is not None:
            yield from tokens(choice, placement)
        elif children:
            yield from tokens(children[0], placement)
    elif tag in {"blip", "imagedata"}:
        yield node, ("vml" if tag == "imagedata" else placement)
    elif tag in {"t", "br", "tab", "cr"}:
        yield (node.text or "") if tag == "t" else ("\t" if tag == "tab" else "\n")
    else:
        for child in node:
            yield from tokens(child, "anchor" if tag == "anchor" else placement)


def paragraphs(body, links, root, folder):
    # Count table and text-box paragraphs in their containing source order.
    counter = 0
    stack = [body]
    while stack:
        node = stack.pop()
        if local(node.tag) in {"del", "moveFrom"}:
            continue
        if node.tag not in PARAGRAPH_TAGS:
            stack.extend(reversed(list(node)))
            continue
        counter += 1
        items, strings = [], []
        for part in tokens(node):
            if isinstance(part, str):
                strings.append(part)
            else:
                if strings:
                    items.append("".join(strings))
                    strings.clear()
                items.append(image_ref(*part, links, root, folder))
        if strings:
            items.append("".join(strings))
        if items:
            yield {"p": counter, "items": items}


def check_position(root, row, following):
    """Only flag a possible gap. A layout anchor or a tiny image is never proof of a missing screenshot."""
    pending = False
    candidates = []
    for item in row["items"]:
        if isinstance(item, str):
            if FIGURE_CUE.search(item):
                pending = True
                candidates.clear()
        elif pending:
            candidates.append(item)
    if not pending:
        return
    if not candidates and following:
        for item in following["items"]:
            if isinstance(item, str):
                if item.strip():
                    break
            else:
                candidates.append(item)
    if not candidates:
        row["warning"] = "WARN 引图后未紧跟图片，核对缺图、错位或浮动排版"
    elif len(candidates) == 1 and "image" in candidates[0]:
        path = root / candidates[0]["image"]
        try:
            if path.stat().st_size <= MAX_HEADER_INPUT_BYTES:
                with Image.open(path, formats=FORMATS) as image:
                    if max(image.size) <= 96:
                        row["warning"] = "WARN 引图后仅有小图，核实是否为提示图标及操作截图是否缺失"
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError, Image.DecompressionBombWarning):
            row["warning"] = "WARN 无法读取引图后的图片规格，需核实图片内容"


def map_document(root, args):
    folder = args["docx_dir"]
    start = args.get("start", 1)
    document = xml_part(root, f"{folder}/word/document.xml")
    body = next((e for e in document if e.tag in BODY_TAGS), None)
    if body is None:
        raise ValueError("未找到 Word 正文")
    try:
        rels = xml_part(root, f"{folder}/word/_rels/document.xml.rels")
    except FileNotFoundError:
        rels = []
    links = {e.get("Id"): e.attrib for e in rels if local(e.tag) == "Relationship"}
    parts = [p.name for p in (root / folder / "word").iterdir() if re.fullmatch(r"(header|footer)\d*\.xml", p.name)]
    result = {"paragraphs": [], "next_start": None, "excluded_header_footer": sorted(parts)}
    used = 0
    rows = paragraphs(body, links, root, folder)
    for row, following in pairwise(chain(rows, [None])):
        if row["p"] < start:
            continue
        check_position(root, row, following)
        length = len(json.dumps(row, ensure_ascii=False))
        if used and used + length > PAGE_CHARS:
            result["next_start"] = row["p"]
            break
        if length > PAGE_CHARS:
            row = {"p": row["p"], "warning": "WARN 段落过长，需单独核对本段文字及图片"}
            length = PAGE_CHARS
        result["paragraphs"].append(row)
        used += length
    if not result["paragraphs"]:
        result["warning"] = "WARN 未取得有效段落，请核实文档范围和起始段号"
    return result


def zoom(root, args):
    path, size = bounded_input(root, args["image_path"])
    if size > MAX_HEADER_INPUT_BYTES:
        raise ValueError("原图超过 64 MiB")
    workspace = root / "workspace"
    info = workspace.lstat()
    if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError("工作区不可用")
    with Image.open(path, formats=FORMATS) as image:
        if image.width * image.height > 20_000_000 or max(image.size) > 65_536:
            raise ValueError("超出安全放大范围，请提供局部原图")
        with ImageOps.exif_transpose(image) as original:
            left, top, right, bottom = args.get("box", [0, 0, *original.size])
            if not (0 <= left < right <= original.width and 0 <= top < bottom <= original.height):
                raise ValueError(f"裁剪超出原图 {original.width}×{original.height} 或区域为空")
            scale = args["scale"]
            if scale not in (3, 4, 5):
                raise ValueError("放大倍率仅支持 3、4、5")
            width, height = (right - left) * scale, (bottom - top) * scale
            if max(width, height) > 2560 or width * height > 4_000_000:
                raise ValueError("放大后超出模型输入范围，请缩小 box 范围后分区复核")
            with original.crop((left, top, right, bottom)) as crop, crop.convert("RGBA") as rgba:
                with rgba.resize((width, height), Image.Resampling.NEAREST) as view:
                    view.info.clear()
                    name = save_view(workspace, view)
    return {"view": f"workspace/{name}", "size": [width, height], "box": [left, top, right, bottom]}


def save_view(workspace, view):
    with tempfile.NamedTemporaryFile(dir=workspace, prefix="qc-view-", suffix=".png", delete=False) as handle:
        target = Path(handle.name)
        try:
            view.save(handle, "PNG")
        except OSError:
            handle.close()
            target.unlink(missing_ok=True)
            raise
    return target.name


def main():
    try:
        payload = json.load(sys.stdin)
        root = Path(payload["session_root"]).resolve(strict=True)
        args = payload["args"]
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            result = map_document(root, args) if "docx_dir" in args else zoom(root, args)
        response = {"ok": True, "result": json.dumps(result, ensure_ascii=False), "files": []}
    except (ValueError, ET.ParseError) as exc:
        response = {"ok": False, "result": f"WARN 截图取证未完成，{exc}", "files": []}
    except (KeyError, OSError, SyntaxError, RecursionError,
            Image.DecompressionBombError, Image.DecompressionBombWarning):
        response = {"ok": False, "result": "WARN 截图取证未完成，请检查解包目录、图片或格式", "files": []}
    json.dump(response, sys.stdout, ensure_ascii=False)


if __name__ == "__main__":
    main()
