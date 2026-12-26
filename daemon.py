#!/usr/bin/env python3
"""Lightweight Alpine Linux / iSH keep-alive cast daemon for Google Nest Hub (2nd Gen).

Auto-discovers the Nest Hub via parallel TCP/8009 subnet scanning (no mDNS),
keeps a web dashboard pinned via DashCast, pauses during active media/alarms/timers,
and respects quiet hours so the Nest Hub dims into its native night clock.
"""

from __future__ import annotations

import argparse
import json
import logging
import signal
import ssl
import sys
import threading
import urllib.error
import urllib.request
from datetime import datetime
from typing import Any

from config import Config
from discovery import CAST_TCP_PORT, EUREKA_HTTPS_PORT, NestHubDiscovery
from quiet_hours import is_quiet_hours, resolve_timezone

logger = logging.getLogger("nest_hub_daemon")

APP_BACKDROP = "E8C28D3C"
APP_DASHCAST = "84912283"

# Player states that indicate active media playback on the Nest Hub.
ACTIVE_MEDIA_STATES = frozenset({"PLAYING", "BUFFERING", "PAUSED"})

# Keywords in Cast status_text / app_display_name indicating an alarm or timer UI.
ALARM_TIMER_KEYWORDS = ("alarm", "timer", "ringing", "snooz")

# Status texts that correspond to an idle Backdrop/Ambient screen.
IDLE_STATUS_TEXTS = frozenset({"", "backdrop", "ambient", "ready to cast"})


def has_active_alarm_or_timer(
    ip: str,
    auth_token: str | None,
    *,
    timeout: float = 2.0,
) -> bool:
    """Optionally query the Nest Hub's local alarms/timers endpoint on port 8443.

    Modern Nest Hub firmware requires a `cast-local-authorization-token` header
    for `/setup/assistant/alarms`. When no token is configured, this returns False
    immediately so polling stays fast and error-free.
    """
    if not auth_token:
        return False

    url = f"https://{ip}:{EUREKA_HTTPS_PORT}/setup/assistant/alarms"
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "cast-local-authorization-token": auth_token,
        },
    )
    ctx = ssl._create_unverified_context()

    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            if resp.status != 200:
                return False
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError) as exc:
        logger.debug("Optional alarm/timer endpoint check skipped (%s)", exc)
        return False

    # Alarm status 2 = ringing; Timer status 1 = active countdown, 3 = ringing.
    for alarm in data.get("alarm", []) or []:
        if alarm.get("status") == 2:
            return True
    for timer in data.get("timer", []) or []:
        if timer.get("status") in (1, 3):
            return True
    return False


def classify_cast_state(
    cast: Any,
    *,
    alarm_or_timer_active: bool = False,
) -> tuple[str, str]:
    """Classify the current Nest Hub state into an actionable category.

    Returns `(state, reason)` where `state` is one of:
      - `"dashcast"`: DashCast (84912283) is already displaying the dashboard.
      - `"busy"`: Active media, another app, alarm, or timer is running.
      - `"idle"`: Backdrop/Ambient (E8C28D3C) or no active app; safe to cast.
    """
    if alarm_or_timer_active:
        return "busy", "active alarm or timer detected via local API"

    app_id = getattr(cast, "app_id", None) or ""
    app_display_name = (getattr(cast, "app_display_name", None) or "").strip()
    status = getattr(cast, "status", None)
    status_text = (getattr(status, "status_text", None) or "").strip()

    if app_id.upper() == APP_DASHCAST:
        return "dashcast", "DashCast is already active"

    # Check if any non-idle app (YouTube, Spotify, Assistant, Timer/Alarm UI, etc.) is running
    if app_id and app_id.upper() != APP_BACKDROP:
        label = app_display_name or app_id
        return "busy", f"another app is active ({label}, app_id={app_id})"

    # Check active media controller playback even when app_id reports Backdrop/empty
    media_controller = getattr(cast, "media_controller", None)
    media_status = getattr(media_controller, "status", None)
    player_state = (getattr(media_status, "player_state", None) or "").upper()
    if player_state in ACTIVE_MEDIA_STATES:
        return "busy", f"media playback is {player_state}"

    # Check status_text / display_name for alarm, timer, or active non-Backdrop activity
    combined_text = f"{app_display_name} {status_text}".lower()
    for keyword in ALARM_TIMER_KEYWORDS:
        if keyword in combined_text:
            return "busy", f"alarm/timer indicator in status ('{status_text or app_display_name}')"

    if status_text and status_text.lower() not in IDLE_STATUS_TEXTS:
        return "busy", f"active status text ('{status_text}')"

    if app_id.upper() == APP_BACKDROP:
        return "idle", f"Nest Hub is on Backdrop/Ambient ({APP_BACKDROP})"

    return "idle", "Nest Hub has no active app"


class NestHubCastDaemon:
    """Keep-alive daemon that maintains DashCast on a Google Nest Hub (2nd Gen)."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self.tz = resolve_timezone(config.timezone)
        self.discovery = NestHubDiscovery(
            config.nest_hub_name,
            fallback_subnet_prefix=config.subnet_prefix,
            workers=config.scan_workers,
            timeout=config.scan_timeout,
        )
        self._cast: Any | None = None
        self._stop_event = threading.Event()
        self._quiet_mode_active = False

    def stop(self) -> None:
        """Signal the daemon loop to exit cleanly."""
        self._stop_event.set()

    def _disconnect(self) -> None:
        """Close the active pychromecast connection cleanly."""
        if self._cast is not None:
            try:
                self._cast.disconnect(timeout=3.0)
            except Exception as exc:  # noqa: BLE001
                logger.debug("Ignoring error during disconnect: %s", exc)
            finally:
                self._cast = None

    def _connect_to_ip(self, ip: str, *, timeout: float = 8.0) -> Any:
        """Connect directly to a Nest Hub IP using pychromecast without mDNS."""
        import pychromecast

        logger.info("Connecting to Nest Hub at %s:%d...", ip, CAST_TCP_PORT)
        cast = pychromecast.get_chromecast_from_host(
            (ip, CAST_TCP_PORT, None, None, self.config.nest_hub_name),
            tries=2,
            retry_wait=1.0,
            timeout=timeout,
        )
        cast.wait(timeout=timeout)
        socket_client = getattr(cast, "socket_client", None)
        if socket_client is not None and not getattr(socket_client, "is_connected", True):
            cast.disconnect(timeout=2.0)
            raise ConnectionError(f"Chromecast socket at {ip} did not stay connected")
        return cast

    def _refresh_status(self, cast: Any, *, timeout: float = 5.0) -> bool:
        """Request a fresh receiver status from the Nest Hub to verify liveness."""
        socket_client = getattr(cast, "socket_client", None)
        if socket_client is None or not getattr(socket_client, "is_connected", False):
            return False

        receiver = getattr(socket_client, "receiver_controller", None)
        if receiver is None or not hasattr(receiver, "update_status"):
            return True

        done = threading.Event()
        ok = {"value": False}

        def _on_status(status: bool = True, *_args: Any, **_kwargs: Any) -> None:
            ok["value"] = bool(status)
            done.set()

        try:
            receiver.update_status(callback_function=_on_status)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Status refresh failed: %s", exc)
            return False

        if not done.wait(timeout=timeout):
            logger.warning("Timed out waiting for Nest Hub status response (%.1fs)", timeout)
            return False

        return ok["value"]

    def _ensure_connected(self) -> tuple[Any, str] | tuple[None, None]:
        """Return a healthy (Chromecast, ip) pair, rescanning only if cached IP fails."""
        # 1. If we already have a live connection, verify it with a fresh status check.
        if self._cast is not None and self.discovery.cached_ip is not None:
            if self._refresh_status(self._cast):
                return self._cast, self.discovery.cached_ip
            logger.warning(
                "Connection to cached IP %s became stale/disconnected; reconnecting...",
                self.discovery.cached_ip,
            )
            self._disconnect()

        # 2. If we have a cached IP, try reconnecting to it once before rescanning.
        if self.discovery.cached_ip is not None:
            cached_ip = self.discovery.cached_ip
            try:
                self._cast = self._connect_to_ip(cached_ip)
                self._refresh_status(self._cast)
                return self._cast, cached_ip
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Reconnect to cached IP %s failed (%s); triggering subnet rescan.",
                    cached_ip,
                    exc,
                )
                self._disconnect()
                self.discovery.invalidate_cache()

        # 3. Cached IP missing or failed -> run fast parallel /24 subnet scan.
        ip = self.discovery.find_target_ip(force_rescan=True)
        if ip is None:
            return None, None

        try:
            self._cast = self._connect_to_ip(ip)
            self._refresh_status(self._cast)
            return self._cast, ip
        except Exception as exc:  # noqa: BLE001
            logger.error("Failed to connect to newly discovered IP %s: %s", ip, exc)
            self._disconnect()
            self.discovery.invalidate_cache()
            return None, None

    def _launch_dashcast(self, cast: Any, *, timeout: float = 15.0) -> bool:
        """Launch DashCast (84912283) and load DASHBOARD_URL with force=True."""
        from pychromecast.controllers.dashcast import DashCastController

        dash = DashCastController()
        cast.register_handler(dash)

        done = threading.Event()
        outcome: dict[str, Any] = {"ok": False, "response": None}

        def _on_loaded(status: bool = True, response: Any = None, *_args: Any, **_kwargs: Any) -> None:
            outcome["ok"] = bool(status)
            outcome["response"] = response
            done.set()

        try:
            logger.info(
                "Launching DashCast (%s) -> %s (force=True)",
                APP_DASHCAST,
                self.config.dashboard_url,
            )
            dash.load_url(
                self.config.dashboard_url,
                force=True,
                callback_function=_on_loaded,
            )
            finished = done.wait(timeout=timeout)
            if not finished:
                logger.warning("Timed out waiting for DashCast load acknowledgment (%.1fs)", timeout)
                return False
            if not outcome["ok"]:
                logger.warning("DashCast reported load failure: %s", outcome["response"])
                return False
            logger.info("DashCast load command succeeded.")
            return True
        except Exception as exc:  # noqa: BLE001
            logger.error("Error launching DashCast: %s", exc)
            return False
        finally:
            try:
                cast.unregister_handler(dash)
            except Exception:  # noqa: BLE001
                pass

    def _handle_quiet_hours(self) -> None:
        """During quiet hours, release DashCast once so Nest Hub dims to its night clock."""
        if not self._quiet_mode_active:
            logger.info(
                "Entering quiet hours (%s-%s %s); pausing casting for native night clock.",
                self.config.quiet_start.strftime("%H:%M") if self.config.quiet_start else "--",
                self.config.quiet_end.strftime("%H:%M") if self.config.quiet_end else "--",
                self.config.timezone,
            )
            self._quiet_mode_active = True

            # Only quit if DashCast itself is running — never interrupt media/alarms.
            if self._cast is not None and self._refresh_status(self._cast):
                if (getattr(self._cast, "app_id", None) or "").upper() == APP_DASHCAST:
                    logger.info("Quitting DashCast so Nest Hub can return to Ambient night clock.")
                    try:
                        self._cast.quit_app()
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("Could not quit DashCast on quiet-hours entry: %s", exc)
            self._disconnect()
        else:
            logger.debug("Quiet hours active; skipping poll.")

    def poll_once(self, *, now: datetime | None = None) -> str:
        """Execute a single poll cycle and return a short status label."""
        current_dt = now or datetime.now(self.tz)

        if is_quiet_hours(current_dt, self.config.quiet_start, self.config.quiet_end):
            self._handle_quiet_hours()
            return "quiet_hours"

        if self._quiet_mode_active:
            logger.info("Quiet hours ended; resuming Nest Hub dashboard keep-alive.")
            self._quiet_mode_active = False

        cast, ip = self._ensure_connected()
        if cast is None or ip is None:
            logger.warning(
                "Nest Hub '%s' unavailable; will retry in %.0fs.",
                self.config.nest_hub_name,
                self.config.poll_interval,
            )
            return "unreachable"

        alarm_or_timer = has_active_alarm_or_timer(ip, self.config.cast_local_auth_token)
        state, reason = classify_cast_state(cast, alarm_or_timer_active=alarm_or_timer)

        if state == "dashcast":
            logger.debug("OK (%s): %s", ip, reason)
            return "already_casting"

        if state == "busy":
            logger.info("Pausing re-cast (%s): %s", ip, reason)
            return "paused_busy"

        logger.info("Nest Hub idle (%s): %s -> casting dashboard.", ip, reason)
        if self._launch_dashcast(cast):
            return "cast_launched"

        # If launching failed, drop the socket so the next cycle reconnects/rescans cleanly.
        self._disconnect()
        return "cast_failed"

    def run_forever(self) -> None:
        """Run the polling loop until stop() is called (SIGINT/SIGTERM)."""
        logger.info(
            "Starting Nest Hub keep-alive daemon (target='%s', poll=%.0fs, quiet=%s-%s %s)",
            self.config.nest_hub_name,
            self.config.poll_interval,
            self.config.quiet_start.strftime("%H:%M") if self.config.quiet_start else "off",
            self.config.quiet_end.strftime("%H:%M") if self.config.quiet_end else "off",
            self.config.timezone,
        )

        try:
            while not self._stop_event.is_set():
                try:
                    self.poll_once()
                except Exception as exc:  # noqa: BLE001
                    logger.exception("Unexpected error in poll cycle: %s", exc)
                    self._disconnect()

                self._stop_event.wait(timeout=self.config.poll_interval)
        finally:
            self._disconnect()
            logger.info("Nest Hub keep-alive daemon stopped.")


def _configure_logging(level_name: str) -> None:
    level = getattr(logging, level_name.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Lightweight iSH / Alpine Linux keep-alive cast daemon for Google Nest Hub."
    )
    parser.add_argument(
        "--env",
        default=".env",
        help="Path to .env configuration file (default: .env)",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single poll cycle and exit.",
    )
    parser.add_argument(
        "--scan-only",
        action="store_true",
        help="Scan the local /24 subnet for Cast devices, print their names/IPs, and exit.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)

    try:
        config = Config.from_env(
            args.env,
            require_dashboard_url=not args.scan_only,
            require_nest_hub_name=not args.scan_only,
        )
    except ValueError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    _configure_logging(config.log_level)

    if args.scan_only:
        discovery = NestHubDiscovery(
            config.nest_hub_name,
            fallback_subnet_prefix=config.subnet_prefix,
            workers=config.scan_workers,
            timeout=config.scan_timeout,
        )
        devices = discovery.discover_all()
        if not devices:
            print("No Cast devices found on TCP/8009.")
            return 1
        print(f"Discovered {len(devices)} Cast device(s):")
        for dev in devices:
            print(f"  - {dev.friendly_name} ({dev.ip}) [{dev.source}]")
        return 0

    daemon = NestHubCastDaemon(config)

    def _handle_signal(signum: int, _frame: Any) -> None:
        logger.info("Received signal %d; shutting down...", signum)
        daemon.stop()

    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)

    if args.once:
        result = daemon.poll_once()
        daemon._disconnect()
        logger.info("Single poll finished with status: %s", result)
        return 0

    daemon.run_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
