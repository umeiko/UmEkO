"""Build the atomic QC skill release and its admin upload copies."""
from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path, PurePosixPath
import sys
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
from scripts.package_skillhub_skills import digest, entry_parts, safe_files

SOURCE = REPO / "skillhub" / "atomic-qc"
VERSION = "1.0.0"
RELEASE_NAME = f"umeko-atomic-qc-skills-v{VERSION}.zip"
logger = logging.getLogger(__name__)


def package(output: Path) -> Path:
    bundle = {path: data.replace(b"\r\n", b"\n") for path, data in safe_files(SOURCE).items()}
    profiles = json.loads(bundle["agent-definitions.json"])
    entries = {PurePosixPath(path).parent.name for path in bundle if path.endswith("/SKILL.md")}
    if len(profiles) != 12 or len(entries) != 12 or {item["slug"] for item in profiles} != entries:
        raise ValueError("Expected twelve matching skill packages and agent profiles")
    files = {name: bundle[name] for name in ("README.md", "agent-definitions.json")}
    for profile in profiles:
        name = profile["slug"]
        entry = bundle[f"{name}/SKILL.md"]
        _, body, fields = entry_parts(entry.decode("utf-8"))
        if (fields.get("name") != name or not fields.get("description") or not body.strip()
                or profile["skill_names"] != [f"{name}.md"] or profile["version"] != VERSION):
            raise ValueError(f"Incompatible admin upload name or profile for {name}")
        files[f"admin-upload/{name}.md"] = entry
    files.update({f"skills/{path}": data for path, data in bundle.items()
                  if PurePosixPath(path).parts[0] in entries})
    output.mkdir(parents=True, exist_ok=True)
    archive_path = output / RELEASE_NAME
    with ZipFile(archive_path, "w") as archive:
        for path, data in sorted(files.items()):
            info = ZipInfo(path, date_time=(2026, 12, 2, 0, 0, 0))
            info.compress_type = ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            archive.writestr(info, data)
    with ZipFile(archive_path) as archive:
        if archive.testzip() is not None or set(archive.namelist()) != set(files):
            raise ValueError("Release ZIP verification failed")
    checksum = f"{digest(archive_path.read_bytes())}  {archive_path.name}\n"
    (output / "SHA256SUMS.txt").write_text(checksum, encoding="utf-8", newline="\n")
    return archive_path


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=REPO / "dist" / "atomic-qc")
    logger.info("Packaged %s", package(parser.parse_args().output_dir))
