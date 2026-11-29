import argparse
import json
import sys
import time
from urllib.error import URLError
from urllib.request import urlopen


def check(base_url: str, expect_audio: bool) -> None:
    base = base_url.rstrip("/")
    for path in ("/health/live", "/health/ready"):
        with urlopen(base + path, timeout=5) as response:
            if response.status != 200:
                raise RuntimeError("Health check failed")
    deadline = time.monotonic() + 60
    while True:
        with urlopen(base + "/api/v1/stream/status", timeout=5) as response:
            status = json.load(response)
        if not expect_audio or status["state"] == "streaming":
            break
        if time.monotonic() >= deadline:
            raise RuntimeError("Audio did not become available")
        time.sleep(1)
    if expect_audio:
        with urlopen(base + "/live.mp3", timeout=10) as response:
            if response.headers.get_content_type() != "audio/mpeg":
                raise RuntimeError("Unexpected audio content type")
            if len(response.read(4096)) < 4096:
                raise RuntimeError("Audio stream is empty or incomplete")
    print("Smoke check passed. Stream state:", status["state"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8080")
    parser.add_argument("--expect-audio", action="store_true")
    arguments = parser.parse_args()
    try:
        check(arguments.base_url, arguments.expect_audio)
    except (URLError, OSError, ValueError, RuntimeError) as error:
        print("Smoke check failed:", type(error).__name__, file=sys.stderr)
        raise SystemExit(1) from None
