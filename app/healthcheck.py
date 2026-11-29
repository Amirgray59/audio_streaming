import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from urllib.request import urlopen

from app.state import read_snapshot


def main() -> int:
    if len(sys.argv) != 2:
        return 1
    if sys.argv[1] == "api":
        try:
            with urlopen("http://127.0.0.1:8000/health/live", timeout=2) as response:
                return 0 if response.status == 200 else 1
        except OSError:
            return 1
    if sys.argv[1] == "ingest":
        snapshot = read_snapshot(Path(os.environ.get("STATE_FILE", "/state/ingest.json")))
        if snapshot is None:
            return 1
        age = (datetime.now(UTC) - snapshot.updated_at).total_seconds()
        return 0 if 0 <= age <= 10 else 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
