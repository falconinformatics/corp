"""Deployment configuration: file (corp.toml), environment (CORP_*), or code."""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field, fields
from pathlib import Path

from .constants import DEFAULT_PORT, DISCOVERY_PORT

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover
    import tomli as tomllib

PRIVATE_NETWORKS = [
    "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16",
    "::1/128", "fc00::/7", "fe80::/10",
]


@dataclass
class ServerConfig:
    data_dir: Path | str = "corp-data"
    server_name: str = "CORP Server"
    host: str = "0.0.0.0"
    port: int = DEFAULT_PORT
    database_url: str = ""  # default: SQLite in data_dir
    tls: bool = True
    tls_cert: str = ""  # default: self-signed certificate in data_dir
    tls_key: str = ""
    discovery: bool = True
    discovery_port: int = DISCOVERY_PORT
    mdns: bool = True
    allowed_networks: list[str] = field(default_factory=lambda: list(PRIVATE_NETWORKS))
    token_hours: int = 24 * 7
    scheduler_seconds: float = 30
    plugins: list[str] = field(default_factory=list)  # "package.module:function"

    def __post_init__(self):
        self.data_dir = Path(self.data_dir)

    @property
    def db_url(self) -> str:
        return self.database_url or f"sqlite:///{(self.data_dir / 'corp.db').as_posix()}"

    @property
    def cert_path(self) -> Path:
        return Path(self.tls_cert) if self.tls_cert else self.data_dir / "corp-server.crt"

    @property
    def key_path(self) -> Path:
        return Path(self.tls_key) if self.tls_key else self.data_dir / "corp-server.key"

    @property
    def backup_dir(self) -> Path:
        return self.data_dir / "backups"

    @classmethod
    def load(cls, data_dir: Path | str | None = None, **overrides) -> "ServerConfig":
        """Defaults < corp.toml < CORP_* environment < explicit overrides."""
        directory = Path(data_dir or os.environ.get("CORP_DATA_DIR") or "corp-data")
        values: dict = {}
        file = directory / "corp.toml"
        if file.exists():
            values.update(tomllib.loads(file.read_text("utf-8")))
        types = {f.name: f for f in fields(cls)}
        unknown = set(values) - set(types)
        if unknown:
            raise ValueError(f"Unknown settings in {file}: {', '.join(sorted(unknown))}")
        defaults = cls()
        for name in types:
            raw = os.environ.get(f"CORP_{name.upper()}")
            if raw is None or name == "data_dir":
                continue
            kind = type(getattr(defaults, name))
            if kind is bool:
                values[name] = raw.strip().lower() in ("1", "true", "yes", "on")
            elif kind is list:
                values[name] = [x.strip() for x in raw.split(",") if x.strip()]
            else:
                values[name] = kind(raw)
        values.update({k: v for k, v in overrides.items() if v is not None})
        values["data_dir"] = directory
        return cls(**values)

    def to_toml(self) -> str:
        def fmt(v):
            if isinstance(v, bool):
                return str(v).lower()
            if isinstance(v, (int, float)):
                return str(v)
            if isinstance(v, list):
                return "[" + ", ".join(fmt(x) for x in v) + "]"
            return '"' + str(v).replace("\\", "\\\\").replace('"', '\\"') + '"'

        return "# CORP server configuration\n" + "".join(
            f"{f.name} = {fmt(getattr(self, f.name))}\n" for f in fields(self) if f.name != "data_dir"
        )
