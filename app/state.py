import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import AwareDatetime, BaseModel, Field

StreamState = Literal["waiting", "streaming", "offline", "retrying", "error"]


class IngestSnapshot(BaseModel):
    schema_version: Literal[1] = 1
    state: StreamState = "waiting"
    updated_at: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))
    last_packet_at: AwareDatetime | None = None
    last_audio_at: AwareDatetime | None = None
    packets_received: int = Field(default=0, ge=0)
    packets_rejected: int = Field(default=0, ge=0)
    packets_dropped: int = Field(default=0, ge=0)
    bytes_received: int = Field(default=0, ge=0)
    restart_count: int = Field(default=0, ge=0)
    ffmpeg_running: bool = False
    error_code: str | None = None


def write_snapshot(path: Path, snapshot: IngestSnapshot) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    snapshot.updated_at = datetime.now(UTC)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(snapshot.model_dump_json(), encoding="utf-8")
    temporary.replace(path)


def read_snapshot(path: Path) -> IngestSnapshot | None:
    try:
        if path.stat().st_size > 65536:
            return None
        return IngestSnapshot.model_validate(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return None
