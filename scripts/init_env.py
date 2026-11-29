import os
import secrets
from pathlib import Path


def initialize(project: Path) -> bool:
    target = project / ".env"
    template = (project / ".env.example").read_text(encoding="utf-8")
    for name in ("ICECAST_SOURCE_PASSWORD", "ICECAST_ADMIN_PASSWORD", "ICECAST_RELAY_PASSWORD"):
        template = template.replace(f"{name}=\n", f"{name}={secrets.token_hex(32)}\n")
    try:
        descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return False
    with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(template)
    return True


if __name__ == "__main__":
    created = initialize(Path(__file__).resolve().parents[1])
    print("Created .env with unique passwords." if created else "Kept existing .env unchanged.")
