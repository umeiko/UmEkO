"""Measure one raster image and write a bounded, non-destructive derivative."""
from __future__ import annotations

from io import BytesIO
import json
import math
from pathlib import Path, PurePosixPath
import re
import stat
import sys
from tempfile import NamedTemporaryFile

from PIL import Image, ImageOps

DEFAULTS = {"max_edge": 4096, "max_pixels": 16_000_000, "max_bytes": 5 * 1024 * 1024}
CAPS = {"max_edge": 16_384, "max_pixels": 64_000_000, "max_bytes": 64 * 1024 * 1024}
FORMATS = ("PNG", "JPEG", "WEBP", "BMP", "GIF", "TIFF")

SKILL_SCRIPT = {
    "description": "实测会话中的静态图片。超过尺寸或大小上限时，生成保留长宽比的缩小副本。",
    "usage": "传入会话内的原图路径，可选覆盖尺寸或字节上限。生成缩小副本时保留原图。",
    "input_schema": {
        "type": "object", "required": ["source_path"], "additionalProperties": False,
        "properties": {
            "source_path": {"type": "string", "minLength": 1},
            "max_edge": {"type": "integer", "minimum": 1, "maximum": 16384},
            "max_pixels": {"type": "integer", "minimum": 1, "maximum": 64000000},
            "max_bytes": {"type": "integer", "minimum": 1024, "maximum": 67108864},
        },
    },
    "outputs": ["status=within_limits 或 resized；缩图路径见 output.output_path"],
    "example_args": {"source_path": "attachments/input.png", "max_edge": 1600},
}


def check_entry(path: Path) -> None:
    info = path.lstat()
    reparse = getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    if stat.S_ISLNK(info.st_mode) or reparse:
        raise ValueError("输入和输出目录不可使用链接")


def source_path(root: Path, relative: str) -> Path:
    parts = PurePosixPath(relative).parts
    if (len(parts) < 2 or parts[0] not in {"attachments", "workspace", "generate"}
            or any(part in {"", ".", ".."} for part in relative.split("/"))
            or any(char in relative for char in ("\\", ":", "\x00"))):
        raise ValueError("source_path 须是会话中的相对文件路径")
    candidate = root
    for part in parts:
        candidate /= part
        check_entry(candidate)
    if not candidate.is_file() or not candidate.resolve().is_relative_to(root):
        raise ValueError("原图文件不可读取")
    return candidate


def fit_dimensions(width, height, max_edge, max_pixels, factor=1.0):
    ratio = min(factor, max_edge / max(width, height), math.sqrt(max_pixels / (width * height)))
    width = max(1, int(width * ratio))
    height = max(1, int(height * ratio))
    if width >= height:
        width = min(width, max_pixels // height)
    else:
        height = min(height, max_pixels // width)
    return width, height


def encode(image, limit, dimensions, fmt):
    for _ in range(24):
        with image.resize(dimensions, Image.Resampling.LANCZOS) as preview, BytesIO() as buffer:
            if fmt == "JPEG":
                preview.save(buffer, format=fmt, quality=90, optimize=True)
            else:
                preview.save(buffer, format=fmt, optimize=True)
            data = buffer.getvalue()
        if len(data) <= limit:
            return data, dimensions
        width, height = dimensions
        if dimensions == (1, 1):
            break
        scale = min(0.85, math.sqrt(limit / len(data)) * 0.95)
        dimensions = max(1, int(width * scale)), max(1, int(height * scale))
    raise ValueError("无法在文件大小限制内编码缩图")


def limits_of(args):
    limits = {}
    for key, default in DEFAULTS.items():
        value = args.get(key, default)
        minimum = 1024 if key == "max_bytes" else 1
        if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= CAPS[key]:
            raise ValueError(f"{key} 必须是 {minimum}–{CAPS[key]} 范围的整数")
        limits[key] = value
    return limits


def derivative(original, path, root, input_size, limits):
    with ImageOps.exif_transpose(original) as oriented:
        has_alpha = oriented.has_transparency_data
        fmt = "JPEG" if original.format == "JPEG" and not has_alpha else "PNG"
        shrink_for_bytes = 0.9 if input_size > limits["max_bytes"] else 1.0
        target = fit_dimensions(*oriented.size, limits["max_edge"], limits["max_pixels"], shrink_for_bytes)
        with oriented.convert("RGBA" if has_alpha else "RGB") as working:
            data, (width, height) = encode(working, limits["max_bytes"], target, fmt)
    directory = root / "generate"
    check_entry(directory)
    if not directory.is_dir():
        raise ValueError("会话产物目录不可用")
    stem = re.sub(r"[^0-9A-Za-z_-]+", "-", path.stem).strip("-")[:40] or "image"
    with NamedTemporaryFile(mode="wb", dir=directory, prefix=stem + "-resized-",
                            suffix=".jpg" if fmt == "JPEG" else ".png", delete=False) as output:
        try:
            output.write(data)
            output.flush()
        except OSError as exc:
            output.close()
            Path(output.name).unlink(missing_ok=True)
            raise OSError("无法写入缩图") from exc
    return {"width": width, "height": height, "bytes": len(data), "format": fmt,
            "output_path": Path(output.name).relative_to(root).as_posix()}


def resize(payload):
    args = payload["args"]
    limits = limits_of(args)
    root = Path(payload["session_root"]).resolve(strict=True)
    path = source_path(root, args["source_path"])
    size = path.stat().st_size
    if size > CAPS["max_bytes"]:
        raise ValueError("暂不处理超过 64 MiB 的原图")
    with Image.open(path, formats=FORMATS) as original:
        if getattr(original, "n_frames", 1) != 1:
            raise ValueError("动画和多页图片需要先选择单帧")
        raw_width, raw_height = original.size
        if raw_width * raw_height > CAPS["max_pixels"]:
            raise ValueError("暂不处理超过 6400 万像素的原图")
        original.load()
        orientation = original.getexif().get(274, 1)
        width, height = (raw_height, raw_width) if orientation in {5, 6, 7, 8} else (raw_width, raw_height)
        before = {"width": width, "height": height, "bytes": size, "format": original.format}
        over = max(width, height) > limits["max_edge"] or width * height > limits["max_pixels"]
        result = {"status": "within_limits", "original": before, "limits": limits}
        if over or size > limits["max_bytes"]:
            result["status"] = "resized"
            result["output"] = derivative(original, path, root, size, limits)
    return result


def main() -> None:
    try:
        details = resize(json.load(sys.stdin))
        output = details.get("output")
        files = [output["output_path"]] if output else []
        response = {"ok": True, "result": json.dumps(details, ensure_ascii=False), "files": files}
    except (OSError, ValueError, KeyError, TypeError, Image.DecompressionBombError) as exc:
        response = {"ok": False, "result": f"无法处理图片（{type(exc).__name__}），请核对原图、格式和规格。"}
        if isinstance(exc, ValueError):
            response["result"] = str(exc)
    json.dump(response, sys.stdout, ensure_ascii=False)
    sys.stdout.flush()


if __name__ == "__main__":
    main()
