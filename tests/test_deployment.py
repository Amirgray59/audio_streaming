from pathlib import Path
from xml.etree import ElementTree

import pytest
import yaml

from app.config import IngestSettings
from deploy.icecast_entrypoint import build_config
from scripts.init_env import initialize

ROOT = Path(__file__).resolve().parents[1]


def test_environment_initialization_preserves_existing_secrets(tmp_path):
    (tmp_path / ".env.example").write_text(
        (ROOT / ".env.example").read_text(encoding="utf-8"), encoding="utf-8"
    )
    assert initialize(tmp_path)
    original = (tmp_path / ".env").read_bytes()
    assert not initialize(tmp_path)
    assert (tmp_path / ".env").read_bytes() == original
    secrets = [
        line.split("=", 1)[1]
        for line in original.decode().splitlines()
        if line.startswith("ICECAST_")
    ]
    assert len(set(secrets)) == 3
    assert all(len(secret) == 64 for secret in secrets)
    settings = IngestSettings(_env_file=tmp_path / ".env")
    assert settings.udp_bind_address.is_unspecified
    assert settings.ingest_allow_any_source
    assert not settings.allowed_networks


def test_icecast_xml_escapes_passwords_and_limits_listeners():
    passwords = {
        "ICECAST_SOURCE_PASSWORD": "<&>" + "s" * 30,
        "ICECAST_ADMIN_PASSWORD": "a" * 32,
        "ICECAST_RELAY_PASSWORD": "r" * 32,
    }
    root = ElementTree.fromstring(build_config({**passwords, "MAX_LISTENERS": "25"}))
    assert root.findtext("authentication/source-password") == passwords["ICECAST_SOURCE_PASSWORD"]
    assert root.findtext("mount/max-listeners") == "25"
    assert root.findtext("limits/sources") == "1"


def test_icecast_rejects_default_or_shared_credentials():
    with pytest.raises(ValueError):
        build_config({})
    with pytest.raises(ValueError):
        build_config(
            dict.fromkeys(
                ["ICECAST_SOURCE_PASSWORD", "ICECAST_ADMIN_PASSWORD", "ICECAST_RELAY_PASSWORD"],
                "same" * 10,
            )
        )


def test_compose_keeps_backend_services_private():
    compose = yaml.safe_load((ROOT / "compose.yaml").read_text(encoding="utf-8"))
    services = compose["services"]
    assert "ports" not in services["api"]
    assert "ports" not in services["icecast"]
    assert "ICECAST_SOURCE_PASSWORD" not in services["api"]["environment"]
    assert "ICECAST_ADMIN_PASSWORD" not in services["ingest"]["environment"]
    assert services["simulator"]["profiles"] == ["demo"]
    assert "${UDP_BIND_ADDRESS:-0.0.0.0}" in services["ingest"]["ports"][0]
    assert services["ingest"]["environment"]["UDP_HOST"] == "0.0.0.0"
    for service in services.values():
        assert service["read_only"]
        assert "ALL" in service["cap_drop"]


def test_proxy_does_not_publish_icecast_admin_or_source_endpoints():
    configuration = (ROOT / "deploy" / "Caddyfile").read_text(encoding="utf-8")
    assert "method GET HEAD" in configuration
    assert "flush_interval -1" in configuration
    assert "/admin" not in configuration
    assert 'respond "Not found" 404' in configuration


def test_compose_tmpfs_mounts_keep_options_with_the_absolute_target():
    compose = yaml.safe_load((ROOT / "compose.yaml").read_text(encoding="utf-8"))
    for service in compose["services"].values():
        mounts = service["tmpfs"]
        assert len(mounts) == 1
        target, separator, options = mounts[0].partition(":")
        assert target == "/tmp" and separator
        assert {"rw", "noexec", "nosuid"}.issubset(options.split(","))
        assert "size=16m" in options.split(",")
