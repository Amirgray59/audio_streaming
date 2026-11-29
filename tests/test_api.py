from datetime import UTC, datetime, timedelta
import httpx
from fastapi.testclient import TestClient

from app.config import ApiSettings
from app.main import create_app
from app.state import IngestSnapshot, write_snapshot

PASSWORD = "a" * 32


def client_for(tmp_path, snapshot=None, xml=b"<icestats/>", status=200):
    state_file = tmp_path / "ingest.json"
    if snapshot is not None:
        write_snapshot(state_file, snapshot)
    settings = ApiSettings(
        _env_file=None,
        state_file=state_file,
        icecast_admin_password=PASSWORD,
        poll_interval=60,
    )

    def respond(request):
        assert request.url.path == "/admin/stats"
        assert request.headers["authorization"].startswith("Basic ")
        return httpx.Response(status, content=xml)

    return TestClient(create_app(settings, httpx.MockTransport(respond)))


def test_offline_device_keeps_application_ready(tmp_path):
    with client_for(tmp_path, IngestSnapshot()) as client:
        assert client.get("/health/live").status_code == 200
        assert client.get("/health/ready").status_code == 200
        assert client.get("/api/v1/stream/status").json()["state"] == "waiting"


def test_streaming_requires_audio_progress_and_mount(tmp_path):
    now = datetime.now(UTC)
    snapshot = IngestSnapshot(
        state="streaming", last_packet_at=now, last_audio_at=now, ffmpeg_running=True
    )
    xml = b'<icestats><source mount="/live.mp3"><listeners>3</listeners></source></icestats>'
    with client_for(tmp_path, snapshot, xml) as client:
        response = client.get("/api/v1/stream/status")
        assert response.json()["state"] == "streaming"
        assert response.json()["listeners"] == 3
        assert PASSWORD not in response.text
        assert "error_code" not in response.json()


def test_stale_audio_is_not_reported_as_streaming(tmp_path):
    now = datetime.now(UTC)
    snapshot = IngestSnapshot(
        state="streaming",
        last_packet_at=now,
        last_audio_at=now - timedelta(seconds=30),
        ffmpeg_running=True,
    )
    xml = b'<icestats><source mount="/live.mp3"><listeners>1</listeners></source></icestats>'
    with client_for(tmp_path, snapshot, xml) as client:
        assert client.get("/api/v1/stream/status").json()["state"] == "offline"


def test_dead_ingest_is_not_reported_as_ready(tmp_path):
    snapshot = IngestSnapshot(updated_at=datetime.now(UTC) - timedelta(seconds=30))
    state_file = tmp_path / "ingest.json"
    state_file.write_text(snapshot.model_dump_json(), encoding="utf-8")
    with client_for(tmp_path) as client:
        assert client.get("/health/ready").status_code == 503
        assert client.get("/health/live").status_code == 200


def test_missing_ingest_is_not_reported_as_ready(tmp_path):
    with client_for(tmp_path) as client:
        assert client.get("/health/ready").status_code == 503


def test_icecast_failure_does_not_break_liveness(tmp_path):
    with client_for(tmp_path, IngestSnapshot(), status=503) as client:
        assert client.get("/health/live").status_code == 200
        assert client.get("/health/ready").status_code == 503
        assert client.get("/api/v1/stream/status").json()["state"] == "error"


def test_invalid_stats_are_not_accepted(tmp_path):
    with client_for(tmp_path, IngestSnapshot(), xml=b"<html>wrong service</html>") as client:
        assert client.get("/health/ready").status_code == 503


def test_player_and_headers(tmp_path):
    with client_for(tmp_path, IngestSnapshot()) as client:
        response = client.get("/")
        assert response.status_code == 200
        assert 'lang="fa" dir="rtl"' in response.text
        assert response.headers["x-content-type-options"] == "nosniff"
        assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
        assert client.get("/static/player.js").status_code == 200
        assert client.get("/docs").status_code == 404
        assert client.get("/openapi.json").status_code == 404
        assert client.post("/api/v1/stream/start").status_code == 404
