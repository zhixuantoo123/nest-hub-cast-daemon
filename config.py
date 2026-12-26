"""Configuration loader for the Nest Hub keep-alive cast daemon.

Uses only the Python standard library so iSH / Alpine Linux installations stay
lightweight and fast with minimal pip dependencies.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import time
from pathlib import Path

from quiet_hours import parse_hhmm


DEFAULT_POLL_INTERVAL = 45.0
DEFAULT_SCAN_WORKERS = 50
DEFAULT_SCAN_TIMEOUT = 0.4
DEFAULT_QUIET_START = "23:30"
DEFAULT_QUIET_END = "07:00"
DEFAULT_TIMEZONE = "Asia/Singapore"
DEFAULT_LOG_LEVEL = "INFO"


def load_dotenv(env_path: str | Path = ".env", *, override: bool = False) -> dict[str, str]:
    """Parse a simple .env file into os.environ without external dependencies.

    Supports KEY=VALUE, optional leading `export `, single/double quoted values,
    and `#` comments. Existing environment variables take precedence unless
    `override=True`.
    """
    path = Path(env_path)
    loaded: dict[str, str] = {}
    if not path.is_file():
        return loaded

    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue

        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key:
            continue

        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        else:
            # Strip inline comments for unquoted values (e.g., `192.168.0  # home`)
            if " #" in value:
                value = value.split(" #", 1)[0].rstrip()

        loaded[key] = value
        if override or key not in os.environ:
            os.environ[key] = value

    return loaded


def normalize_subnet_prefix(raw: str | None) -> str | None:
    """Validate and normalize a /24 subnet prefix like '192.168.0'."""
    if not raw:
        return None
    cleaned = raw.strip().rstrip(".")
    parts = cleaned.split(".")
    if len(parts) == 4:
        # Allow users who accidentally enter e.g. 192.168.0.0 or 192.168.0.1
        parts = parts[:3]
    if len(parts) != 3:
        raise ValueError(
            f"Invalid SUBNET_PREFIX '{raw}'. Expected three octets like '192.168.0'."
        )
    for part in parts:
        if not part.isdigit() or not (0 <= int(part) <= 255):
            raise ValueError(
                f"Invalid SUBNET_PREFIX '{raw}'. Each octet must be between 0 and 255."
            )
    return ".".join(str(int(p)) for p in parts)


@dataclass(frozen=True)
class Config:
    """Validated runtime configuration for the cast daemon."""

    nest_hub_name: str
    dashboard_url: str
    subnet_prefix: str | None = None
    poll_interval: float = DEFAULT_POLL_INTERVAL
    scan_workers: int = DEFAULT_SCAN_WORKERS
    scan_timeout: float = DEFAULT_SCAN_TIMEOUT
    quiet_start: time | None = None
    quiet_end: time | None = None
    timezone: str = DEFAULT_TIMEZONE
    log_level: str = DEFAULT_LOG_LEVEL
    cast_local_auth_token: str | None = None

    @classmethod
    def from_env(
        cls,
        env_path: str | Path = ".env",
        *,
        require_dashboard_url: bool = True,
        require_nest_hub_name: bool = True,
    ) -> "Config":
        """Load and validate configuration from .env and environment variables."""
        load_dotenv(env_path)

        nest_hub_name = os.environ.get("NEST_HUB_NAME", "").strip()
        dashboard_url = os.environ.get("DASHBOARD_URL", "").strip()
        subnet_prefix = normalize_subnet_prefix(os.environ.get("SUBNET_PREFIX", ""))

        if require_nest_hub_name and not nest_hub_name:
            raise ValueError("NEST_HUB_NAME must be set in .env or environment.")
        if require_dashboard_url and not dashboard_url:
            raise ValueError("DASHBOARD_URL must be set in .env or environment.")
        if dashboard_url and not dashboard_url.startswith(("http://", "https://")):
            raise ValueError(
                f"DASHBOARD_URL must start with http:// or https:// (got '{dashboard_url}')."
            )

        poll_interval = float(os.environ.get("POLL_INTERVAL_SECONDS", DEFAULT_POLL_INTERVAL))
        if poll_interval <= 0:
            raise ValueError("POLL_INTERVAL_SECONDS must be positive.")

        scan_workers = int(os.environ.get("SCAN_WORKERS", DEFAULT_SCAN_WORKERS))
        if scan_workers < 1:
            raise ValueError("SCAN_WORKERS must be at least 1.")

        scan_timeout = float(os.environ.get("SCAN_TIMEOUT_SECONDS", DEFAULT_SCAN_TIMEOUT))
        if scan_timeout <= 0:
            raise ValueError("SCAN_TIMEOUT_SECONDS must be positive.")

        quiet_start_raw = os.environ.get("QUIET_START", DEFAULT_QUIET_START).strip()
        quiet_end_raw = os.environ.get("QUIET_END", DEFAULT_QUIET_END).strip()

        if quiet_start_raw and quiet_end_raw:
            quiet_start = parse_hhmm(quiet_start_raw)
            quiet_end = parse_hhmm(quiet_end_raw)
        elif not quiet_start_raw and not quiet_end_raw:
            quiet_start = None
            quiet_end = None
        else:
            raise ValueError("Both QUIET_START and QUIET_END must be set, or both left empty.")

        timezone = os.environ.get("TIMEZONE", DEFAULT_TIMEZONE).strip() or DEFAULT_TIMEZONE
        log_level = os.environ.get("LOG_LEVEL", DEFAULT_LOG_LEVEL).strip().upper() or DEFAULT_LOG_LEVEL
        auth_token = os.environ.get("CAST_LOCAL_AUTH_TOKEN", "").strip() or None

        return cls(
            nest_hub_name=nest_hub_name,
            dashboard_url=dashboard_url,
            subnet_prefix=subnet_prefix,
            poll_interval=poll_interval,
            scan_workers=scan_workers,
            scan_timeout=scan_timeout,
            quiet_start=quiet_start,
            quiet_end=quiet_end,
            timezone=timezone,
            log_level=log_level,
            cast_local_auth_token=auth_token,
        )
