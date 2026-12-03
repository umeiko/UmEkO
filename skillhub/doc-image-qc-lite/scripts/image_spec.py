"""Inspect the raster headers of session inputs and return text-only findings."""
from __future__ import annotations

import json
from pathlib import Path, PurePosixPath
import stat
import sys
import warnings

from PIL import Image

DEFAULT_LIMITS = {"max_bytes": 5 * 1024 * 1024, "max_edge": 4096, "max_pixels": 16_000_000}
MAX_HEADER_INPUT_BYTES = 64 * 1024 * 1024
FORMATS = ("PNG", "JPEG", "WEBP", "GIF", "BMP", "TIFF")

SKILL_SCRIPT = {
    "description": "只读会话原图字节数、格式、宽高和总像素，返回规格检查的文本结果。",
    "usage": "传入 1–40 个会话相对图片路径，可按任务要求覆盖三项阈值。",
    "input_schema": {
        "type": "object",
        "required": ["image_paths"],
        "additionalProperties": False,
        "properties": {
            "image_paths": {
                "type": "array", "minItems": 1, "maxItems": 40,
                "items": {"type": "string", "minLength": 1},
            },
            "max_bytes": {"type": "integer", "minimum": 1},
            "max_edge": {"type": "integer", "minimum": 1},
            "max_pixels": {"type": "integer", "minimum": 1},
        },
    },
    "outputs": ["工具返回文本中的 JSON 包含 limits 和逐图 results；没有结果文件"],
    "example_args": {"image_paths": ["attachments/sample.png"], "max_edge": 4096},
}


def bounded_input(root: Path, relative: str) -> tuple[Path, int]:
    parts = PurePosixPath(relative).parts
    if (len(parts) < 2 or parts[0] not in {"attachments", "workspace", "generate"}
            or any(part in {"", ".", ".."} for part in relative.split("/"))
            or any(character in relative for character in ("\\", ":", "\x00"))):
        raise ValueError("原图须为会话内规范的相对路径")
    path = root
    for part in parts:
        path /= part
        info = path.lstat()
        reparse = getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        if stat.S_ISLNK(info.st_mode) or reparse:
            raise ValueError("原图路径不能经过链接")
    if not stat.S_ISREG(info.st_mode) or not path.resolve().is_relative_to(root):
        raise ValueError("原图路径须指向会话内的普通文件")
    return path, info.st_size


def measure(root: Path, relative: str, limits: dict[str, int]) -> dict:
    result = {"image": relative, "status": "NA"}
    try:
        path, size = bounded_input(root, relative)
    except (OSError, ValueError):
        result["reason"] = "未取得可读取的会话原图"
    else:
        result["size_bytes"] = size
        over = ["max_bytes"] if size > limits["max_bytes"] else []
        try:
            if size > MAX_HEADER_INPUT_BYTES:
                raise ValueError("文件超过原图读取上限")
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                with Image.open(path, formats=FORMATS) as image:
                    width, height = image.size
                    result.update(width=width, height=height, pixels=width * height, format=image.format)
            if max(width, height) > limits["max_edge"]:
                over.append("max_edge")
            if width * height > limits["max_pixels"]:
                over.append("max_pixels")
            result["status"] = "PASS"
        except (Image.DecompressionBombError, Image.DecompressionBombWarning):
            result["reason"] = "原图触及图片读取安全上限，宽高未核实"
        except (OSError, SyntaxError, ValueError, OverflowError):
            result["reason"] = "图片头部无法读取或格式不支持，宽高未核实"
        if over:
            result.update(status="WARN", exceeded=over)
    return result


def inspect_images(payload: dict) -> dict:
    root = Path(payload["session_root"]).resolve(strict=True)
    args = payload["args"]
    limits = {key: args.get(key, default) for key, default in DEFAULT_LIMITS.items()}
    if any(isinstance(value, bool) or not isinstance(value, int) or value < 1 for value in limits.values()):
        raise ValueError("图片规格阈值须为正整数")
    paths = args["image_paths"]
    if not isinstance(paths, list) or not 1 <= len(paths) <= 40 or any(not isinstance(path, str) for path in paths):
        raise ValueError("image_paths 须为包含 1–40 个图片路径的数组")
    return {"limits": limits, "results": [measure(root, path, limits) for path in dict.fromkeys(paths)]}


def main() -> None:
    try:
        details = inspect_images(json.load(sys.stdin))
        response = {"ok": True, "result": json.dumps(details, ensure_ascii=False), "files": []}
    except (OSError, ValueError, KeyError, TypeError):
        response = {"ok": False, "result": "无法开始原图检查，请核对图片路径和规格阈值。", "files": []}
    json.dump(response, sys.stdout, ensure_ascii=False)
    sys.stdout.flush()


if __name__ == "__main__":
    main()
