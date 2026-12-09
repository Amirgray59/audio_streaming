import http.client
import json

import pytest

from scripts import configure_voice_domain as setup


@pytest.mark.parametrize("existing_config", [None, "voice"])
@pytest.mark.parametrize("include_mode", ["wildcard", "single"])
def test_failed_certificate_issuance_restores_existing_routing_and_secrets(
    tmp_path, monkeypatch, capsys, existing_config, include_mode
):
    configuration_directory = tmp_path / "conf.d"
    certificates = tmp_path / "certificates"
    webroot = tmp_path / "webroot"
    for directory in (configuration_directory, certificates, webroot):
        directory.mkdir()
    environment = tmp_path / ".env"
    original_environment = b"ICECAST_ADMIN_PASSWORD=do-not-print-this\r\nWEB_HTTP_PORT=8080\r\n"
    environment.write_bytes(original_environment)
    other_site = configuration_directory / "default.conf"
    original_other_site = b"server {\n    listen 80;\n    server_name rashnoiot.com;\n}\n"
    other_site.write_bytes(original_other_site)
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
            loaded = (
                active_configuration
                + "# configuration file /etc/nginx/conf.d/default.conf:\n"
                + other_site.read_text()
            )
            explicit_include = f'include "/etc/nginx/conf.d/{setup.CONFIG_NAME}";'
            if target.exists() and (
                include_mode == "wildcard" or explicit_include in other_site.read_text()
            ):
                loaded += f"# configuration file /etc/nginx/conf.d/{setup.CONFIG_NAME}:\n"
                loaded += target.read_text()
            return loaded
        if arguments[:2] == ["docker", "run"]:
            if include_mode == "single":
                assert other_site.read_bytes().startswith(original_other_site)
                assert f'include "/etc/nginx/conf.d/{setup.CONFIG_NAME}";' in other_site.read_text()
            else:
                assert other_site.read_bytes() == original_other_site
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
    assert other_site.read_bytes() == original_other_site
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


def test_enabling_an_explicit_include_is_idempotent(tmp_path, monkeypatch):
    existing = tmp_path / "default.conf"
    original = b"server {\n    listen 80;\n    server_name other.example;\n}\n"
    existing.write_bytes(original)
    voice_path = f"/etc/nginx/conf.d/{setup.CONFIG_NAME}"

    def fake_command(arguments, **kwargs):
        loaded = "# configuration file /etc/nginx/conf.d/default.conf:\n"
        loaded += existing.read_text()
        if f'include "{voice_path}";' in existing.read_text():
            loaded += f"# configuration file {voice_path}:\nserver {{}}\n"
        return loaded

    monkeypatch.setattr(setup, "command", fake_command)
    originals = {}
    setup.ensure_config_loaded("test-nginx", tmp_path, originals)
    setup.ensure_config_loaded("test-nginx", tmp_path, originals)
    assert existing.read_bytes() == original + f'\ninclude "{voice_path}";\n'.encode()
    assert originals == {existing: original}
    assert len(list(tmp_path.glob("*.backup-*"))) == 1


def test_an_include_is_not_added_to_a_server_location_snippet(tmp_path, monkeypatch):
    existing = tmp_path / "default.conf"
    original = b"location / {\n    return 404;\n}\n"
    existing.write_bytes(original)
    monkeypatch.setattr(
        setup,
        "command",
        lambda *args, **kwargs: (
            "# configuration file /etc/nginx/conf.d/default.conf:\n" + original.decode()
        ),
    )
    with pytest.raises(RuntimeError, match="no mounted HTTP server configuration"):
        setup.ensure_config_loaded("test-nginx", tmp_path, {})
    assert existing.read_bytes() == original


@pytest.mark.parametrize("public_status", [200, 520])
def test_public_failure_identifies_a_working_origin_and_removes_the_probe(
    tmp_path, monkeypatch, capsys, public_status
):
    def local_request(path):
        return 200, (tmp_path / path.lstrip("/")).read_bytes()

    monkeypatch.setattr(setup, "origin_http_request", local_request)
    monkeypatch.setattr(setup, "public_http_request", lambda address: (public_status, b"other app"))
    monkeypatch.setattr(setup.time, "sleep", lambda delay: None)
    with pytest.raises(RuntimeError, match=f"HTTP {public_status}.*local Nginx challenge PASSED"):
        setup.check_public_challenge(tmp_path)
    assert not list(tmp_path.rglob("voice-check-*"))
    assert "Local Nginx challenge passed" in capsys.readouterr().out


def test_local_failure_does_not_blame_or_probe_cloudflare(tmp_path, monkeypatch):
    public_requests = []

    def failed_request(path):
        raise http.client.RemoteDisconnected("Remote end closed connection without response")

    monkeypatch.setattr(setup, "origin_http_request", failed_request)
    monkeypatch.setattr(
        setup, "public_http_request", lambda address: public_requests.append(address)
    )
    monkeypatch.setattr(setup.time, "sleep", lambda delay: None)
    with pytest.raises(RuntimeError, match="local Nginx or webroot problem"):
        setup.check_public_challenge(tmp_path)
    assert public_requests == []
    assert not list(tmp_path.rglob("voice-check-*"))
