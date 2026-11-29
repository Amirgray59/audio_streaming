import asyncio
import socket
import subprocess
import threading
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from time import monotonic

import imageio_ffmpeg

from app.config import IngestSettings
from app.ingest import IngestRunner


class SourceCollector(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), SourceHandler)
        self.audio_bytes = 0
        self.connections = 0
        self.lock = threading.Lock()


class SourceHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_PUT(self):
        if self.path != "/live.mp3" or not self.headers.get("Authorization", "").startswith(
            "Basic "
        ):
            self.send_error(403)
            return
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()
        self.wfile.flush()
        with self.server.lock:
            self.server.connections += 1
        self.connection.settimeout(15)
        with suppress(OSError):
            while chunk := self.rfile.read(1024):
                with self.server.lock:
                    self.server.audio_bytes += len(chunk)
        self.close_connection = True

    def log_message(self, format_string, *arguments):
        pass


async def wait_until(condition, timeout=15):
    deadline = monotonic() + timeout
    while not condition():
        if monotonic() > deadline:
            raise AssertionError("Timed out waiting for audio state")
        await asyncio.sleep(0.05)


def test_real_ffmpeg_udp_ingest_recovers_after_source_returns(tmp_path):
    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    encoded = subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=44100",
            "-t",
            "2",
            "-ac",
            "1",
            "-c:a",
            "libmp3lame",
            "-b:a",
            "128k",
            "-f",
            "mp3",
            "-write_xing",
            "0",
            "-id3v2_version",
            "0",
            "pipe:1",
        ],
        check=True,
        capture_output=True,
        timeout=15,
    ).stdout
    collector = SourceCollector()
    thread = threading.Thread(target=collector.serve_forever, daemon=True)
    thread.start()

    async def exercise():
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        settings = IngestSettings(
            _env_file=None,
            state_file=tmp_path / "ingest.json",
            icecast_host="127.0.0.1",
            icecast_port=collector.server_port,
            icecast_source_password="s" * 32,
            udp_host="127.0.0.1",
            udp_port=port,
            ingest_allowed_cidrs="127.0.0.1/32",
            ingest_idle_timeout=1,
            ingest_startup_timeout=10,
            retry_max_seconds=1,
            ffmpeg_binary=ffmpeg,
        )
        runner = IngestRunner(settings)
        receiver = asyncio.create_task(runner.run())
        sender = None

        async def transmit():
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
                udp.setblocking(False)
                loop = asyncio.get_running_loop()
                while True:
                    for offset in range(0, len(encoded), 1024):
                        packet = encoded[offset : offset + 1024]
                        await loop.sock_sendto(udp, packet, ("127.0.0.1", port))
                        await asyncio.sleep(len(packet) / 16000)

        try:
            await wait_until(settings.state_file.exists, timeout=3)
            assert runner.snapshot.state == "waiting"
            sender = asyncio.create_task(transmit())
            await wait_until(lambda: runner.snapshot.state == "streaming")
            await wait_until(lambda: collector.audio_bytes > 4096)
            sender.cancel()
            await asyncio.gather(sender, return_exceptions=True)
            sender = None
            await wait_until(lambda: runner.snapshot.state == "offline", timeout=6)
            assert not runner.snapshot.ffmpeg_running
            previous_audio = runner.snapshot.last_audio_at
            sender = asyncio.create_task(transmit())
            await wait_until(
                lambda: (
                    runner.snapshot.state == "streaming"
                    and runner.snapshot.last_audio_at > previous_audio
                    and collector.connections >= 2
                )
            )
            assert runner.snapshot.restart_count >= 1
        finally:
            if sender is not None:
                sender.cancel()
                await asyncio.gather(sender, return_exceptions=True)
            runner.stop_event.set()
            await asyncio.wait_for(receiver, timeout=6)

    try:
        asyncio.run(exercise())
    finally:
        collector.shutdown()
        collector.server_close()
        thread.join(timeout=2)
