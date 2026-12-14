"""Generate image metadata at build time and expose only known fields to administrators."""
from datetime import datetime, timezone
import os
from pathlib import Path

from pydantic import BaseModel

from umeko import __version__

METADATA = Path(__file__).resolve().parents[1] / "_build_info.json"


class BuildInfo(BaseModel):
    version: str = __version__
    commit: str = "unknown"
    branch: str = "unknown"
    build_time: datetime | None = None


def current_build() -> BuildInfo:
    if not METADATA.is_file():
        return BuildInfo()
    return BuildInfo.model_validate_json(METADATA.read_bytes())


if __name__ == "__main__":
    metadata = BuildInfo(commit=os.environ.get("BUILD_COMMIT") or "unknown",
                         branch=os.environ.get("BUILD_BRANCH") or "unknown",
                         build_time=datetime.now(timezone.utc))
    METADATA.write_text(metadata.model_dump_json(), encoding="utf-8")
