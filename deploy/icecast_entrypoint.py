import base64
import os
import sys
from pathlib import Path
from urllib.request import Request, urlopen
from xml.etree import ElementTree


def build_config(environment: dict[str, str]) -> bytes:
    passwords = [
        environment.get(name, "")
        for name in ("ICECAST_SOURCE_PASSWORD", "ICECAST_ADMIN_PASSWORD", "ICECAST_RELAY_PASSWORD")
    ]
    if any(len(password) < 24 for password in passwords) or len(set(passwords)) != 3:
        raise ValueError("Three different passwords of at least 24 characters are required")
    listeners = int(environment.get("MAX_LISTENERS", "50"))
    if not 1 <= listeners <= 10000:
        raise ValueError("Invalid listener limit")
    root = ElementTree.Element("icecast")

    def element(parent, name, value):
        child = ElementTree.SubElement(parent, name)
        child.text = str(value)
        return child

    element(root, "location", "Private streaming service")
    element(root, "admin", "admin@localhost")
    limits = ElementTree.SubElement(root, "limits")
    for name, value in {
        "clients": listeners + 8,
        "sources": 1,
        "queue-size": 131072,
        "client-timeout": 30,
        "header-timeout": 10,
        "source-timeout": 10,
        "burst-on-connect": 1,
        "burst-size": 8192,
    }.items():
        element(limits, name, value)
    authentication = ElementTree.SubElement(root, "authentication")
    element(authentication, "source-password", passwords[0])
    element(authentication, "admin-user", "admin")
    element(authentication, "admin-password", passwords[1])
    element(authentication, "relay-password", passwords[2])
    element(root, "hostname", "localhost")
    listen = ElementTree.SubElement(root, "listen-socket")
    element(listen, "port", 8080)
    element(listen, "bind-address", "0.0.0.0")
    element(root, "fileserve", 0)
    paths = ElementTree.SubElement(root, "paths")
    for name, value in {
        "basedir": "/usr/share/icecast2",
        "logdir": "/tmp",
        "webroot": "/usr/share/icecast2/web",
        "adminroot": "/usr/share/icecast2/admin",
        "pidfile": "/tmp/icecast.pid",
    }.items():
        element(paths, name, value)
    mount = ElementTree.SubElement(root, "mount", {"type": "normal"})
    element(mount, "mount-name", "/live.mp3")
    element(mount, "max-listeners", listeners)
    element(mount, "public", 0)
    logs = ElementTree.SubElement(root, "logging")
    for name, value in {
        "accesslog": "access.log",
        "errorlog": "error.log",
        "loglevel": 2,
        "logsize": 1024,
        "logarchive": 0,
    }.items():
        element(logs, name, value)
    security = ElementTree.SubElement(root, "security")
    element(security, "chroot", 0)
    return ElementTree.tostring(root, encoding="utf-8", xml_declaration=True)


def healthcheck() -> int:
    password = os.environ.get("ICECAST_ADMIN_PASSWORD", "")
    authorization = base64.b64encode(f"admin:{password}".encode()).decode()
    request = Request(
        "http://127.0.0.1:8080/admin/stats", headers={"Authorization": f"Basic {authorization}"}
    )
    try:
        with urlopen(request, timeout=2) as response:
            root = ElementTree.fromstring(response.read(262144))
        return 0 if root.tag == "icestats" else 1
    except (OSError, ElementTree.ParseError):
        return 1


def main() -> None:
    if sys.argv[1:] == ["--healthcheck"]:
        raise SystemExit(healthcheck())
    try:
        configuration = build_config(dict(os.environ))
    except ValueError:
        print("Invalid Icecast configuration; check passwords and listener limit", file=sys.stderr)
        raise SystemExit(2) from None
    path = Path("/tmp/icecast.xml")
    path.write_bytes(configuration)
    path.chmod(0o600)
    os.execvp("icecast2", ["icecast2", "-c", str(path)])


if __name__ == "__main__":
    main()
