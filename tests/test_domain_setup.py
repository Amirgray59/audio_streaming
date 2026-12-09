import json

import pytest

from scripts import configure_voice_domain as setup


@pytest.mark.parametrize("existing_config", [None, "voice"])
def test_failed_certificate_issuance_restores_existing_routing_and_secrets(
    tmp_path, monkeypatch, capsys, existing_config
):
    configuration_directory = tmp_path / "conf.d"
    certificates = tmp_path / "certificates"
    webroot = tmp_path / "webroot"
    for directory in (configuration_directory, certificates, webroot):
        directory.mkdir()
    environment = tmp_path / ".env"
    original_environment = b"ICECAST_ADMIN_PASSWORD=do-not-print-this\r\nWEB_HTTP_PORT=8080\r\n"
    environment.write_bytes(original_environment)
    other_site = configuration_directory / "rashnoiot.com.conf"
    other_site.write_bytes(b"other-site-configuration")
    target = configuration_directory / setup.CONFIG_NAME
    previous_config = None
    if existing_config:
        previous_config = setup.render_config(
            "/original/fullchain.pem", "/original/privkey.pem"
        ).encode()
        target.write_bytes(previous_config)
    inspected = {
        "State": {"Running": True},
        "NetworkSettings": {"Networks": {"backend_default": {}}},
        "Mounts": [
            {"Source": str(configuration_directory), "Destination": "/etc/nginx/conf.d"},
            {"Source": str(certificates), "Destination": "/etc/letsencrypt"},
            {"Source": str(webroot), "Destination": "/var/www/certbot"},
        ],
    }
    active_configuration = """# configuration file /etc/nginx/nginx.conf:
http {
    server {
        server_name rashnoiot.com;
        ssl_certificate /etc/letsencrypt/live/rashnoiot.com/fullchain.pem;
        ssl_certificate_key /etc/letsencrypt/live/rashnoiot.com/privkey.pem;
    }
}
"""
    reloads = []

    def fake_command(arguments, **kwargs):
        if arguments[:2] == ["docker", "inspect"]:
            return json.dumps([inspected])
        if arguments[-1] == "-T":
            return active_configuration
        if arguments[:2] == ["docker", "run"]:
            raise RuntimeError("Certificate validation failed")
        if arguments[-2:] == ["-s", "reload"]:
            reloads.append(target.read_bytes() if target.exists() else None)
        return ""

    monkeypatch.setattr(setup, "ROOT", tmp_path)
    monkeypatch.setattr(setup, "command", fake_command)
    monkeypatch.setattr(setup, "check_public_challenge", lambda source: None)

    with pytest.raises(RuntimeError, match="Certificate validation failed"):
        setup.configure("rashno_nginx", "test-certbot")

    assert environment.read_bytes() == original_environment
    assert (target.read_bytes() if target.exists() else None) == previous_config
    assert other_site.read_bytes() == b"other-site-configuration"
    assert len(reloads) == 2
    assert reloads[-1] == previous_config
    output = capsys.readouterr()
    assert "do-not-print-this" not in output.out + output.err


def test_an_existing_domain_in_another_file_is_not_silently_shadowed():
    configuration = """# configuration file /etc/nginx/nginx.conf:
http {
    server { server_name rashnoiot.com; }
}
# configuration file /etc/nginx/conf.d/custom.conf:
server {
    server_name VOICE.RASHNOIOT.COM;
}
"""
    with pytest.raises(RuntimeError, match="custom.conf"):
        setup.reject_duplicate_domain(configuration)
