from ipaddress import IPv4Address, IPv4Network, ip_network
from pathlib import Path

from pydantic import Field, HttpUrl, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class BaseConfig(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    state_file: Path = Path("state/ingest.json")


class ApiSettings(BaseConfig):
    icecast_url: HttpUrl = HttpUrl("http://icecast:8080")
    icecast_admin_password: SecretStr = Field(min_length=24)
    poll_interval: float = Field(default=2, ge=0.1, le=60)
    state_stale_seconds: float = Field(default=10, ge=2, le=300)
    audio_stale_seconds: float = Field(default=8, ge=1, le=300)

    @field_validator("icecast_url")
    @classmethod
    def validate_icecast_url(cls, value: HttpUrl) -> HttpUrl:
        if value.username or value.password or value.query or value.fragment:
            raise ValueError("Icecast URL must not contain credentials, query or fragment")
        if value.path not in (None, "/"):
            raise ValueError("Icecast URL must not contain a path")
        return value


class IngestSettings(BaseConfig):
    icecast_host: str = "icecast"
    icecast_port: int = Field(default=8080, ge=1, le=65535)
    icecast_source_password: SecretStr = Field(min_length=24)
    udp_host: str = "127.0.0.1"
    udp_port: int = Field(default=1234, ge=1, le=65535)
    udp_bind_address: IPv4Address = IPv4Address("127.0.0.1")
    ingest_allowed_cidrs: str = ""
    ingest_allow_any_source: bool = False
    ingest_idle_timeout: float = Field(default=8, ge=1, le=300)
    ingest_startup_timeout: float = Field(default=20, ge=2, le=300)
    ingest_max_datagram_bytes: int = Field(default=2048, ge=64, le=65507)
    ingest_packets_per_second: int = Field(default=256, ge=1, le=100000)
    ingest_bytes_per_second: int = Field(default=262144, ge=1024, le=10000000)
    queue_packets: int = Field(default=128, ge=1, le=4096)
    retry_max_seconds: float = Field(default=15, ge=1, le=120)
    ffmpeg_binary: str = "ffmpeg"

    @field_validator("icecast_host")
    @classmethod
    def validate_host(cls, value: str) -> str:
        if (
            not value
            or len(value) > 253
            or any(
                character not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-"
                for character in value
            )
        ):
            raise ValueError("Icecast host must be an IPv4 address or hostname")
        return value

    @property
    def allowed_networks(self) -> tuple[IPv4Network, ...]:
        try:
            networks = tuple(
                ip_network(value.strip(), strict=False)
                for value in self.ingest_allowed_cidrs.split(",")
                if value.strip()
            )
        except ValueError:
            raise ValueError(
                "INGEST_ALLOWED_CIDRS must contain valid IPv4 networks separated by commas"
            ) from None
        if any(not isinstance(network, IPv4Network) for network in networks):
            raise ValueError("INGEST_ALLOWED_CIDRS only supports IPv4 source networks")
        return networks

    @model_validator(mode="after")
    def validate_sources(self) -> "IngestSettings":
        networks = self.allowed_networks
        if not networks and not self.ingest_allow_any_source:
            raise ValueError(
                "Set INGEST_ALLOWED_CIDRS, or use INGEST_ALLOW_ANY_SOURCE=true with "
                "UDP_BIND_ADDRESS=127.0.0.1 for local tests"
            )
        if not self.ingest_allow_any_source and any(network.prefixlen == 0 for network in networks):
            raise ValueError(
                "INGEST_ALLOWED_CIDRS cannot include 0.0.0.0/0 without "
                "INGEST_ALLOW_ANY_SOURCE=true for local tests"
            )
        if not self.udp_bind_address.is_loopback and (not networks or self.ingest_allow_any_source):
            raise ValueError(
                "UDP_BIND_ADDRESS is public; set INGEST_ALLOWED_CIDRS to the device source "
                "IP/CIDR and INGEST_ALLOW_ANY_SOURCE=false, or use "
                "UDP_BIND_ADDRESS=127.0.0.1 for local tests"
            )
        return self
