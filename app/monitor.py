import asyncio
from datetime import UTC, datetime
from xml.etree import ElementTree

import httpx
from pydantic import AwareDatetime, BaseModel

from app.config import ApiSettings
from app.state import StreamState, read_snapshot


class PublicStatus(BaseModel):
    state: StreamState = "waiting"
    listeners: int = 0
    last_audio_at: AwareDatetime | None = None
    checked_at: AwareDatetime


class StreamMonitor:
    def __init__(self, settings: ApiSettings, client: httpx.AsyncClient):
        self.settings = settings
        self.client = client
        self.ready = False
        self.status = PublicStatus(checked_at=datetime.now(UTC))

    async def refresh(self) -> None:
        now = datetime.now(UTC)
        snapshot = read_snapshot(self.settings.state_file)
        fresh = snapshot is not None and (
            0 <= (now - snapshot.updated_at).total_seconds() <= self.settings.state_stale_seconds
        )
        reachable = False
        source_present = False
        listeners = 0
        try:
            response = await self.client.get("/admin/stats")
            response.raise_for_status()
            if len(response.content) > 262144:
                raise ValueError("Oversized stats response")
            root = ElementTree.fromstring(response.content)
            if root.tag != "icestats":
                raise ValueError("Invalid stats response")
            reachable = True
            for source in root.findall("source"):
                if source.get("mount") == "/live.mp3":
                    source_present = True
                    listeners = max(0, int(source.findtext("listeners", "0")))
        except (httpx.HTTPError, ValueError, ElementTree.ParseError):
            reachable = False

        self.ready = reachable and fresh
        if not self.ready:
            state = "error"
        elif snapshot.last_packet_at is None:
            state = "waiting"
        elif (
            source_present
            and snapshot.ffmpeg_running
            and snapshot.state == "streaming"
            and snapshot.last_audio_at is not None
            and 0
            <= (now - snapshot.last_audio_at).total_seconds()
            <= self.settings.audio_stale_seconds
        ):
            state = "streaming"
        elif snapshot.state in ("error", "retrying"):
            state = snapshot.state
        else:
            state = "offline"
        self.status = PublicStatus(
            state=state,
            listeners=listeners if source_present and reachable else 0,
            last_audio_at=snapshot.last_audio_at if snapshot else None,
            checked_at=now,
        )

    async def run(self) -> None:
        while True:
            await self.refresh()
            await asyncio.sleep(self.settings.poll_interval)
