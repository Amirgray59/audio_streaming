import asyncio
import logging
import signal
import socket
from contextlib import suppress
from datetime import UTC, datetime
from ipaddress import IPv4Address
from time import monotonic
from urllib.parse import quote

from pydantic import ValidationError

from app.config import IngestSettings
from app.state import IngestSnapshot, write_snapshot

logger = logging.getLogger("audio.ingest")


class PacketReceiver(asyncio.DatagramProtocol):
    def __init__(self, runner: "IngestRunner"):
        self.runner = runner
        self.window_started = monotonic()
        self.window_packets = 0
        self.window_bytes = 0

    def datagram_received(self, data: bytes, address: tuple[str, int]) -> None:
        settings = self.runner.settings
        snapshot = self.runner.snapshot
        source = IPv4Address(address[0])
        if self.runner.networks and not any(source in network for network in self.runner.networks):
            snapshot.packets_rejected += 1
            return
        if not data or len(data) > settings.ingest_max_datagram_bytes:
            snapshot.packets_rejected += 1
            return
        now = monotonic()
        if now - self.window_started >= 1:
            self.window_started = now
            self.window_packets = 0
            self.window_bytes = 0
        self.window_packets += 1
        self.window_bytes += len(data)
        if (
            self.window_packets > settings.ingest_packets_per_second
            or self.window_bytes > settings.ingest_bytes_per_second
        ):
            snapshot.packets_dropped += 1
            return
        snapshot.packets_received += 1
        snapshot.bytes_received += len(data)
        snapshot.last_packet_at = datetime.now(UTC)
        self.runner.last_packet_time = now
        try:
            self.runner.queue.put_nowait(data)
        except asyncio.QueueFull:
            snapshot.packets_dropped += 1


class IngestRunner:
    def __init__(self, settings: IngestSettings):
        self.settings = settings
        self.networks = settings.allowed_networks
        self.snapshot = IngestSnapshot()
        self.queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=settings.queue_packets)
        self.stop_event = asyncio.Event()
        self.last_packet_time: float | None = None
        self.last_audio_time: float | None = None
        self.last_output_time = -1
        self.attempts = 0

    def ffmpeg_command(self) -> list[str]:
        password = quote(self.settings.icecast_source_password.get_secret_value(), safe="")
        destination = (
            f"icecast://source:{password}@{self.settings.icecast_host}:"
            f"{self.settings.icecast_port}/live.mp3"
        )
        return [
            self.settings.ffmpeg_binary,
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-nostats",
            "-progress",
            "pipe:1",
            "-stats_period",
            "1",
            "-f",
            "mp3",
            "-probesize",
            "32768",
            "-analyzeduration",
            "1000000",
            "-i",
            "pipe:0",
            "-map",
            "0:a:0",
            "-c:a",
            "copy",
            "-f",
            "mp3",
            "-write_xing",
            "0",
            "-id3v2_version",
            "0",
            "-content_type",
            "audio/mpeg",
            "-flush_packets",
            "1",
            "-rw_timeout",
            "5000000",
            destination,
        ]

    async def heartbeat(self) -> None:
        while True:
            write_snapshot(self.settings.state_file, self.snapshot)
            await asyncio.sleep(1)

    async def read_progress(self, process: asyncio.subprocess.Process) -> None:
        while line := await process.stdout.readline():
            if not line.startswith(b"out_time_us="):
                continue
            try:
                output_time = int(line.partition(b"=")[2])
            except ValueError:
                continue
            if output_time > self.last_output_time and output_time > 0:
                self.last_output_time = output_time
                self.last_audio_time = monotonic()
                self.snapshot.last_audio_at = datetime.now(UTC)
                self.snapshot.state = "streaming"
                self.snapshot.error_code = None

    async def discard_errors(self, process: asyncio.subprocess.Process) -> None:
        while await process.stderr.read(4096):
            pass

    async def feed(self, process: asyncio.subprocess.Process, first_packet: bytes) -> None:
        packet = first_packet
        while True:
            process.stdin.write(packet)
            await asyncio.wait_for(process.stdin.drain(), timeout=3)
            packet = await self.queue.get()

    async def watchdog(self, started: float) -> str:
        while True:
            await asyncio.sleep(0.25)
            now = monotonic()
            if self.last_packet_time is None or (
                now - self.last_packet_time > self.settings.ingest_idle_timeout
            ):
                return "source_timeout"
            if self.last_audio_time is None:
                if now - started > self.settings.ingest_startup_timeout:
                    return "audio_start_timeout"
            elif now - self.last_audio_time > self.settings.ingest_idle_timeout:
                return "audio_stalled"

    async def stop_process(self, process: asyncio.subprocess.Process) -> None:
        if process.stdin is not None:
            process.stdin.close()
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.terminate()
            try:
                await asyncio.wait_for(process.wait(), timeout=3)
            except TimeoutError:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.wait()

    async def stream(self, first_packet: bytes) -> str:
        self.last_audio_time = None
        self.last_output_time = -1
        self.snapshot.state = "retrying"
        self.snapshot.error_code = None
        self.snapshot.restart_count = self.attempts
        self.attempts += 1
        try:
            process = await asyncio.create_subprocess_exec(
                *self.ffmpeg_command(),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError:
            return "ffmpeg_unavailable"
        self.snapshot.ffmpeg_running = True
        progress = asyncio.create_task(self.read_progress(process))
        errors = asyncio.create_task(self.discard_errors(process))
        feeder = asyncio.create_task(self.feed(process, first_packet))
        watchdog = asyncio.create_task(self.watchdog(monotonic()))
        exited = asyncio.create_task(process.wait())
        stopped = asyncio.create_task(self.stop_event.wait())
        tasks = [progress, errors, feeder, watchdog, exited, stopped]
        try:
            done, _ = await asyncio.wait(
                [feeder, watchdog, exited, stopped], return_when=asyncio.FIRST_COMPLETED
            )
            if stopped in done:
                return "shutdown"
            if watchdog in done:
                return watchdog.result()
            return "ffmpeg_exit"
        finally:
            await self.stop_process(process)
            self.snapshot.ffmpeg_running = False
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    def discard_queue(self) -> None:
        while not self.queue.empty():
            self.queue.get_nowait()
            self.snapshot.packets_dropped += 1

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        transport, _ = await loop.create_datagram_endpoint(
            lambda: PacketReceiver(self),
            local_addr=(self.settings.udp_host, self.settings.udp_port),
            family=socket.AF_INET,
        )
        heartbeat = asyncio.create_task(self.heartbeat())
        failures = 0
        logger.info("UDP receiver started")
        try:
            while not self.stop_event.is_set():
                if heartbeat.done():
                    heartbeat.result()
                try:
                    packet = await asyncio.wait_for(self.queue.get(), timeout=1)
                except TimeoutError:
                    if self.snapshot.last_packet_at is not None:
                        self.snapshot.state = "offline"
                    continue
                reason = await self.stream(packet)
                if reason == "shutdown":
                    break
                self.snapshot.error_code = reason
                self.snapshot.state = "offline" if reason == "source_timeout" else "retrying"
                logger.warning("Audio session ended: %s", reason)
                failures = 0 if self.last_audio_time is not None else min(failures + 1, 8)
                delay = min(2**failures, self.settings.retry_max_seconds)
                try:
                    await asyncio.wait_for(self.stop_event.wait(), timeout=delay)
                except TimeoutError:
                    pass
                self.discard_queue()
        finally:
            transport.close()
            heartbeat.cancel()
            await asyncio.gather(heartbeat, return_exceptions=True)
            self.snapshot.ffmpeg_running = False
            self.snapshot.state = "offline"
            write_snapshot(self.settings.state_file, self.snapshot)


async def serve() -> None:
    try:
        settings = IngestSettings()
    except ValidationError as error:
        for issue in error.errors(include_input=False, include_context=False, include_url=False):
            field = ".".join(str(part).upper() for part in issue["loc"]) or "source settings"
            logger.error("Invalid ingest configuration [%s]: %s", field, issue["msg"])
        raise SystemExit(2) from None
    except ValueError:
        logger.error("Invalid ingest configuration; check environment settings")
        raise SystemExit(2) from None
    runner = IngestRunner(settings)
    loop = asyncio.get_running_loop()
    for signal_number in (signal.SIGTERM, signal.SIGINT):
        with suppress(NotImplementedError):
            loop.add_signal_handler(signal_number, runner.stop_event.set)
    await runner.run()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    asyncio.run(serve())
