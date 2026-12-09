import argparse
import http.client
import json
import os
import re
import secrets
import shlex
import socket
import ssl
import subprocess
import sys
import time
from pathlib import Path, PurePosixPath
from urllib.error import HTTPError
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
DOMAIN = "voice.rashnoiot.com"
CONFIG_NAME = f"{DOMAIN}.conf"


def command(arguments, *, environment=None, timeout=120, show_error=True):
    result = subprocess.run(
        arguments,
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if result.returncode:
        detail = result.stderr.strip()[-3000:] if show_error else ""
        raise RuntimeError(f"{arguments[0]} failed: {detail}")
    return result.stdout


def mount_source(container, destination):
    for mount in container["Mounts"]:
        if mount["Destination"].rstrip("/") == destination:
            source = Path(mount["Source"])
            if not source.is_dir():
                raise RuntimeError(f"Mounted directory is not available on this host: {source}")
            return source
    raise RuntimeError(f"The Nginx container needs a persistent mount for {destination}")


def nginx_files(configuration):
    return re.findall(
        r"^# configuration file ([^\n]+):\n(.*?)(?=^# configuration file |\Z)",
        configuration,
        flags=re.MULTILINE | re.DOTALL,
    )


def reject_duplicate_domain(configuration):
    for filename, content in nginx_files(configuration):
        if filename == f"/etc/nginx/conf.d/{CONFIG_NAME}":
            continue
        for names in re.findall(r"^\s*server_name\s+([^;]+);", content, re.MULTILINE):
            if DOMAIN in {name.lower() for name in shlex.split(names)}:
                raise RuntimeError(f"{DOMAIN} already has a server block in {filename}")


def certificate_paths(configuration):
    paths = []
    for directive in ("ssl_certificate", "ssl_certificate_key"):
        match = re.search(rf"^\s*{directive}\s+([^;]+);", configuration, re.MULTILINE)
        if not match:
            raise RuntimeError(f"The existing HTTPS configuration has no {directive}")
        values = shlex.split(match.group(1))
        if len(values) != 1 or any(character in values[0] for character in '$\n\r";'):
            raise RuntimeError(f"Unsupported {directive} path")
        paths.append(values[0])
    return tuple(paths)


def render_config(certificate, private_key, *, bootstrap=False):
    challenge = """    location ^~ /.well-known/acme-challenge/ {
        root /var/www/certbot;
        default_type text/plain;
        try_files $uri =404;
    }
"""
    if bootstrap:
        application = "    location / { return 503; }\n"
    else:
        application = """    location / {
        resolver 127.0.0.11 valid=10s ipv6=off;
        set $voice_upstream live-audio-web:80;
        proxy_pass http://$voice_upstream;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_buffering off;
        proxy_cache off;
        proxy_read_timeout 3600s;
        proxy_send_timeout 3600s;
    }
"""
    return (
        "server {\n    listen 80;\n    listen [::]:80;\n"
        f"    server_name {DOMAIN};\n\n{challenge}\n{application}}}\n\n"
        "server {\n    listen 443 ssl;\n    listen [::]:443 ssl;\n"
        f"    server_name {DOMAIN};\n"
        f'    ssl_certificate "{certificate}";\n'
        f'    ssl_certificate_key "{private_key}";\n\n'
        f"{challenge}\n{application}}}\n"
    )


def update_environment(content, values):
    remaining = dict(values)
    lines = []
    for line in content.splitlines():
        key = line.partition("=")[0].strip()
        if key in values:
            lines.append(f"{key}={values[key]}")
            remaining.pop(key, None)
        else:
            lines.append(line)
    lines.extend(f"{key}={value}" for key, value in remaining.items())
    return "\n".join(lines) + "\n"


def write_config(path, content):
    temporary = path.with_suffix(".pending")
    temporary.write_bytes(content.encode("utf-8") if isinstance(content, str) else content)
    temporary.chmod(path.stat().st_mode & 0o777 if path.exists() else 0o644)
    temporary.replace(path)


def ensure_config_loaded(container, directory, originals):
    configuration = command(["docker", "exec", container, "nginx", "-T"], show_error=False)
    loaded_files = dict(nginx_files(configuration))
    voice_path = f"/etc/nginx/conf.d/{CONFIG_NAME}"
    if voice_path in loaded_files:
        return
    for filename, content in loaded_files.items():
        container_path = PurePosixPath(filename)
        if container_path.parent != PurePosixPath("/etc/nginx/conf.d"):
            continue
        if not re.search(r"^\s*server\s*\{", content, re.MULTILINE):
            continue
        included_file = directory / container_path.name
        if included_file.is_symlink() or not included_file.is_file():
            continue
        original = included_file.read_bytes()
        originals[included_file] = original
        backup = included_file.with_name(f"{included_file.name}.backup-{time.time_ns()}")
        backup.write_bytes(original)
        backup.chmod(0o600)
        print(
            f"Nginx does not load the domain file; enabling it through {filename} "
            f"(backup: {backup})...",
            flush=True,
        )
        write_config(included_file, original + f'\ninclude "{voice_path}";\n'.encode())
        enabled = command(["docker", "exec", container, "nginx", "-T"], show_error=False)
        if voice_path not in dict(nginx_files(enabled)):
            raise RuntimeError(f"Nginx still does not load {voice_path}")
        return
    raise RuntimeError(
        f"Nginx does not include {voice_path}, and no mounted HTTP server configuration "
        "is available for enabling it. Check the includes in /etc/nginx/nginx.conf."
    )


def reload_nginx(container):
    command(["docker", "exec", container, "nginx", "-t"])
    command(["docker", "exec", container, "nginx", "-s", "reload"])


def restore_configurations(originals, container):
    for path, original in originals.items():
        if original is None:
            path.unlink(missing_ok=True)
        else:
            write_config(path, original)
    reload_nginx(container)


def origin_http_request(path):
    connection = http.client.HTTPConnection("127.0.0.1", 80, timeout=10)
    try:
        connection.request("GET", path, headers={"Host": DOMAIN, "Cache-Control": "no-cache"})
        response = connection.getresponse()
        return response.status, response.read(1024)
    finally:
        connection.close()


def public_http_request(address):
    try:
        response = urlopen(address, timeout=15)
    except HTTPError as error:
        response = error
    with response:
        return response.status, response.read(1024)


def wait_for_challenge(request, token, description):
    detail = "No response"
    for attempt in range(5):
        try:
            status, body = request()
            if status == 200 and body == token.encode("ascii"):
                return
            detail = f"HTTP {status}"
            if status == 200:
                detail += " with unexpected challenge content"
        except (OSError, ValueError, http.client.HTTPException) as error:
            detail = str(error)
        print(f"{description}: {detail} (attempt {attempt + 1}/5)", flush=True)
        if attempt < 4:
            time.sleep(2)
    raise RuntimeError(f"{description}: {detail}")


def check_public_challenge(webroot):
    token = secrets.token_hex(16)
    challenge = webroot / ".well-known" / "acme-challenge" / f"voice-check-{token}"
    challenge.parent.mkdir(parents=True, exist_ok=True)
    (webroot / ".well-known").chmod(0o755)
    challenge.parent.chmod(0o755)
    challenge.write_text(token, encoding="ascii")
    challenge.chmod(0o644)
    path = f"/.well-known/acme-challenge/{challenge.name}"
    try:
        print("Checking the local Nginx challenge route on port 80...", flush=True)
        try:
            wait_for_challenge(
                lambda: origin_http_request(path), token, "Local Nginx challenge failed"
            )
        except RuntimeError as error:
            raise RuntimeError(
                f"{error}. This is a local Nginx or webroot problem; "
                "the public DNS/Cloudflare route has not been tested yet."
            ) from error
        print("Local Nginx challenge passed; checking the public HTTP route...", flush=True)
        try:
            wait_for_challenge(
                lambda: public_http_request(f"http://{DOMAIN}{path}"),
                token,
                "Public HTTP challenge failed",
            )
        except RuntimeError as error:
            raise RuntimeError(
                f"{error}. The local Nginx challenge PASSED, but the public URL "
                f"http://{DOMAIN}{path} did not return the same token. "
                "Check DNS and Cloudflare origin/redirect rules for this hostname: "
                "HTTP port 80 must reach this VPS with the original Host header, "
                "and the ACME path must be reachable. No certificate was requested."
            ) from error
    finally:
        challenge.unlink(missing_ok=True)


def check_origin_https():
    context = ssl.create_default_context()
    with socket.create_connection(("127.0.0.1", 443), timeout=15) as connection:
        with context.wrap_socket(connection, server_hostname=DOMAIN) as secured:
            request = f"GET /health/live HTTP/1.1\r\nHost: {DOMAIN}\r\nConnection: close\r\n\r\n"
            secured.sendall(request.encode("ascii"))
            response = http.client.HTTPResponse(secured)
            response.begin()
            if response.status != 200 or json.loads(response.read(4096)) != {"status": "ok"}:
                raise RuntimeError("The origin HTTPS route does not reach the audio application")


def check_public_application():
    address = f"https://{DOMAIN}/health/live?voice_check={secrets.token_hex(8)}"
    with urlopen(address, timeout=15) as response:
        if response.status != 200 or json.load(response) != {"status": "ok"}:
            raise RuntimeError("The public domain does not reach the audio application")


def configure(container_name, certbot_image):
    environment_path = ROOT / ".env"
    original_environment = environment_path.read_bytes()
    inspected = json.loads(command(["docker", "inspect", container_name]))[0]
    if not inspected["State"]["Running"]:
        raise RuntimeError(f"{container_name} is not running")
    networks = inspected["NetworkSettings"]["Networks"]
    network = next((name for name in networks if name not in {"host", "none", "bridge"}), None)
    if network is None:
        raise RuntimeError("Nginx needs a Docker network with container DNS support")
    configuration_directory = mount_source(inspected, "/etc/nginx/conf.d")
    certificates = mount_source(inspected, "/etc/letsencrypt")
    webroot = mount_source(inspected, "/var/www/certbot")
    active_configuration = command(
        ["docker", "exec", container_name, "nginx", "-T"], show_error=False
    )
    if not nginx_files(active_configuration):
        raise RuntimeError("Could not read the active Nginx configuration")
    reject_duplicate_domain(active_configuration)
    old_certificate, old_key = certificate_paths(active_configuration)
    target = configuration_directory / CONFIG_NAME
    original_config = target.read_bytes() if target.exists() else None
    originals = {target: original_config}
    if original_config is not None:
        names = re.findall(r"^\s*server_name\s+([^;]+);", original_config.decode(), re.MULTILINE)
        if not names or any(shlex.split(value) != [DOMAIN] for value in names):
            raise RuntimeError(f"Refusing to overwrite a configuration for other domains: {target}")
    print("Preparing Certbot image...", flush=True)
    command(["docker", "pull", certbot_image], timeout=600)
    if original_config is not None:
        backup = target.with_name(f"{target.name}.backup-{time.time_ns()}")
        backup.write_bytes(original_config)
        backup.chmod(0o600)
        print(f"Configuration backup: {backup}", flush=True)
    settings = {"NGINX_NETWORK": network, "NGINX_NETWORK_EXTERNAL": "true"}
    environment = {**os.environ, **settings}
    changed = False
    try:
        environment_path.write_text(
            update_environment(original_environment.decode("utf-8"), settings), encoding="utf-8"
        )
        command(["docker", "compose", "config", "--quiet"], environment=environment)
        print("Applying audio networking and connecting its proxy to Nginx...", flush=True)
        command(
            ["docker", "compose", "up", "--no-build", "-d", "icecast", "api"],
            environment=environment,
        )
        command(
            [
                "docker",
                "compose",
                "up",
                "--no-build",
                "--no-deps",
                "--force-recreate",
                "-d",
                "proxy",
            ],
            environment=environment,
        )
        changed = True
        write_config(target, render_config(old_certificate, old_key, bootstrap=True))
        ensure_config_loaded(container_name, configuration_directory, originals)
        reload_nginx(container_name)
        print("Checking certificate validation routes...", flush=True)
        check_public_challenge(webroot)
        print(f"Obtaining or renewing the certificate for {DOMAIN}...", flush=True)
        command(
            [
                "docker",
                "run",
                "--rm",
                "--mount",
                f"type=bind,source={certificates},target=/etc/letsencrypt",
                "--mount",
                f"type=bind,source={webroot},target=/var/www/certbot",
                certbot_image,
                "certonly",
                "--non-interactive",
                "--agree-tos",
                "--register-unsafely-without-email",
                "--webroot",
                "--webroot-path",
                "/var/www/certbot",
                "--preferred-challenges",
                "http",
                "--cert-name",
                DOMAIN,
                "--domain",
                DOMAIN,
                "--keep-until-expiring",
                "--no-directory-hooks",
            ],
            timeout=600,
        )
        certificate = f"/etc/letsencrypt/live/{DOMAIN}/fullchain.pem"
        private_key = f"/etc/letsencrypt/live/{DOMAIN}/privkey.pem"
        write_config(target, render_config(certificate, private_key))
        reload_nginx(container_name)
        for attempt in range(10):
            try:
                check_origin_https()
                break
            except (OSError, ValueError, RuntimeError):
                if attempt == 9:
                    raise
                time.sleep(2)
        check_public_application()
    except BaseException:
        if changed:
            print(
                "Setup failed; restoring the previous Nginx route...", file=sys.stderr, flush=True
            )
            try:
                restore_configurations(originals, container_name)
            except (OSError, RuntimeError, subprocess.SubprocessError) as rollback_error:
                print(f"Nginx rollback failed: {rollback_error}", file=sys.stderr)
        environment_path.write_bytes(original_environment)
        raise
    print(f"Ready: https://{DOMAIN}", flush=True)
    print("The direct IP:8080 route remains available.", flush=True)
    print(f"Persistent Nginx configuration: {target}", flush=True)
    print(
        "For certificate renewal, rerun this command before expiry or use "
        "the existing Certbot renewal process and reload Nginx."
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--nginx-container", default="rashno_nginx")
    parser.add_argument("--certbot-image", default="docker.arvancloud.ir/certbot/certbot:latest")
    arguments = parser.parse_args()
    if sys.platform != "linux":
        parser.error("Run this command on the Linux VPS, from the updated project directory")
    try:
        configure(arguments.nginx_container, arguments.certbot_image)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"Domain setup failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
