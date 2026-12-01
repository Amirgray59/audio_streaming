import asyncio
from datetime import UTC, datetime
from time import monotonic

import pytest
from pydantic import ValidationError

from app.config import IngestSettings
from app.ingest import IngestRunner, PacketReceiver, serve
from app.state import IngestSnapshot, read_snapshot, write_snapshot


def settings_for(tmp_path, **overrides):
    return IngestSettings(
        _env_file=None,
        state_file=tmp_path / "ingest.json",
        icecast_source_password="s" * 32,
        ingest_allowed_cidrs="203.0.113.7/32",
        **overrides,
    )


@pytest.mark.parametrize("binding", ["127.0.0.1", "0.0.0.0"])
def test_disallowed_sender_does_not_enter_audio_queue(tmp_path, binding):
    runner = IngestRunner(settings_for(tmp_path, udp_bind_address=binding))
    PacketReceiver(runner).datagram_received(b"audio", ("198.51.100.2", 4444))
    assert runner.queue.empty()
    assert runner.snapshot.packets_rejected == 1
    assert runner.snapshot.last_packet_at is None


def test_configured_allowlist_is_honored_with_local_allow_any(tmp_path):
    runner = IngestRunner(settings_for(tmp_path, ingest_allow_any_source=True))
    PacketReceiver(runner).datagram_received(b"audio", ("198.51.100.2", 4444))
    assert runner.queue.empty()


def test_packet_size_limits(tmp_path):
    runner = IngestRunner(settings_for(tmp_path, ingest_max_datagram_bytes=64))
    receiver = PacketReceiver(runner)
    receiver.datagram_received(b"", ("203.0.113.7", 4444))
    receiver.datagram_received(b"x" * 65, ("203.0.113.7", 4444))
    assert runner.queue.empty()
    assert runner.snapshot.packets_rejected == 2


def test_queue_is_bounded(tmp_path):
    runner = IngestRunner(settings_for(tmp_path, queue_packets=1))
    receiver = PacketReceiver(runner)
    receiver.datagram_received(b"first", ("203.0.113.7", 4444))
    receiver.datagram_received(b"second", ("203.0.113.7", 4444))
    assert runner.queue.qsize() == 1
    assert runner.queue.get_nowait() == b"first"
    assert runner.snapshot.packets_dropped == 1


def test_packet_rate_is_limited(tmp_path):
    runner = IngestRunner(settings_for(tmp_path, ingest_packets_per_second=1))
    receiver = PacketReceiver(runner)
    receiver.datagram_received(b"first", ("203.0.113.7", 4444))
    receiver.datagram_received(b"second", ("203.0.113.7", 4444))
    assert runner.snapshot.packets_received == 1
    assert runner.snapshot.packets_dropped == 1


def test_byte_rate_is_limited(tmp_path):
    runner = IngestRunner(settings_for(tmp_path, ingest_bytes_per_second=1024))
    receiver = PacketReceiver(runner)
    receiver.datagram_received(b"x" * 700, ("203.0.113.7", 4444))
    receiver.datagram_received(b"x" * 700, ("203.0.113.7", 4444))
    assert runner.snapshot.bytes_received == 700
    assert runner.snapshot.packets_dropped == 1


def test_public_binding_accepts_restricted_source_configuration(tmp_path):
    configured = settings_for(tmp_path, udp_bind_address="0.0.0.0")
    assert str(configured.allowed_networks[0]) == "203.0.113.7/32"


@pytest.mark.parametrize("allowed_cidrs", ["", "0.0.0.0/0"])
def test_public_allow_any_accepts_packets_from_different_sources(tmp_path, allowed_cidrs):
    settings = IngestSettings(
        _env_file=None,
        state_file=tmp_path / "ingest.json",
        icecast_source_password="s" * 32,
        udp_bind_address="0.0.0.0",
        ingest_allowed_cidrs=allowed_cidrs,
        ingest_allow_any_source=True,
    )
    runner = IngestRunner(settings)
    receiver = PacketReceiver(runner)
    receiver.datagram_received(b"first", ("203.0.113.7", 4444))
    receiver.datagram_received(b"second", ("198.51.100.2", 5555))
    assert runner.queue.get_nowait() == b"first"
    assert runner.queue.get_nowait() == b"second"
    assert runner.snapshot.packets_received == 2
    assert runner.snapshot.packets_rejected == 0


@pytest.mark.parametrize("binding", ["127.0.0.1", "0.0.0.0"])
def test_unrestricted_ingest_is_rejected_by_default(binding):
    with pytest.raises(ValidationError):
        IngestSettings(_env_file=None, icecast_source_password="s" * 32, udp_bind_address=binding)


@pytest.mark.parametrize(
    ("overrides", "expected_setting"),
    [
        (
            {"udp_bind_address": "0.0.0.0", "ingest_allowed_cidrs": ""},
            "INGEST_ALLOWED_CIDRS",
        ),
        ({"icecast_source_password": "never-log-this"}, "ICECAST_SOURCE_PASSWORD"),
        ({"ingest_allowed_cidrs": "never-log-this"}, "INGEST_ALLOWED_CIDRS"),
    ],
)
def test_invalid_configuration_logs_reason_without_values(
    tmp_path, monkeypatch, caplog, overrides, expected_setting
):
    def invalid_settings():
        return IngestSettings(
            _env_file=None,
            **{
                "state_file": tmp_path / "ingest.json",
                "icecast_source_password": "s" * 32,
                "ingest_allowed_cidrs": "203.0.113.7/32",
                **overrides,
            },
        )

    monkeypatch.setattr("app.ingest.IngestSettings", invalid_settings)
    with pytest.raises(SystemExit) as stopped:
        asyncio.run(serve())
    assert stopped.value.code == 2
    assert expected_setting in caplog.text
    assert "never-log-this" not in caplog.text
    assert "s" * 32 not in caplog.text


def test_idle_watchdog_does_not_need_new_packets(tmp_path):
    async def exercise():
        runner = IngestRunner(settings_for(tmp_path, ingest_idle_timeout=1))
        assert await runner.watchdog(0) == "source_timeout"

    asyncio.run(exercise())


def test_active_packets_without_audio_reach_startup_timeout(tmp_path):
    async def exercise():
        runner = IngestRunner(settings_for(tmp_path, ingest_startup_timeout=2))
        runner.last_packet_time = monotonic()
        assert await runner.watchdog(monotonic() - 3) == "audio_start_timeout"

    asyncio.run(exercise())


def test_public_allowlist_cannot_be_unrestricted():
    with pytest.raises(ValidationError):
        IngestSettings(
            _env_file=None,
            icecast_source_password="s" * 32,
            udp_bind_address="0.0.0.0",
            ingest_allowed_cidrs="0.0.0.0/0",
        )


def test_snapshot_round_trip_and_malformed_state(tmp_path):
    path = tmp_path / "state.json"
    snapshot = IngestSnapshot(last_packet_at=datetime.now(UTC), packets_received=2)
    write_snapshot(path, snapshot)
    assert read_snapshot(path).packets_received == 2
    assert not path.with_suffix(".tmp").exists()
    path.write_text("{incomplete", encoding="utf-8")
    assert read_snapshot(path) is None
