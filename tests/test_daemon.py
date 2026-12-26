"""Unit tests for the Nest Hub keep-alive cast daemon (stdlib only, no LAN required)."""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime, time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import config
import daemon
import discovery
import quiet_hours


class TestConfigAndDotenv(unittest.TestCase):
    def test_load_dotenv_and_config_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            env_file = Path(tmpdir) / ".env"
            env_file.write_text(
                "\n".join(
                    [
                        "# Sample config",
                        'NEST_HUB_NAME="Kitchen Display"',
                        'DASHBOARD_URL="https://dash.local/home"',
                        "SUBNET_PREFIX=192.168.0  # inline comment",
                        'QUIET_START="23:30"',
                        'QUIET_END="07:00"',
                    ]
                ),
                encoding="utf-8",
            )

            with mock.patch.dict(os.environ, {}, clear=True):
                cfg = config.Config.from_env(env_file)

            self.assertEqual(cfg.nest_hub_name, "Kitchen Display")
            self.assertEqual(cfg.dashboard_url, "https://dash.local/home")
            self.assertEqual(cfg.subnet_prefix, "192.168.0")
            self.assertEqual(cfg.poll_interval, 45.0)
            self.assertEqual(cfg.scan_workers, 50)
            self.assertEqual(cfg.scan_timeout, 0.4)
            self.assertEqual(cfg.quiet_start, time(23, 30))
            self.assertEqual(cfg.quiet_end, time(7, 0))
            self.assertEqual(cfg.timezone, "Asia/Singapore")

    def test_normalize_subnet_prefix_accepts_three_or_four_octets(self) -> None:
        self.assertEqual(config.normalize_subnet_prefix("192.168.0"), "192.168.0")
        self.assertEqual(config.normalize_subnet_prefix("192.168.0.0"), "192.168.0")
        with self.assertRaises(ValueError):
            config.normalize_subnet_prefix("999.168.0")


class TestQuietHours(unittest.TestCase):
    def test_overnight_quiet_window(self) -> None:
        tz = quiet_hours.resolve_timezone("Asia/Singapore")
        start = time(23, 30)
        end = time(7, 0)

        self.assertFalse(quiet_hours.is_quiet_hours(datetime(2026, 1, 1, 23, 29, tzinfo=tz), start, end))
        self.assertTrue(quiet_hours.is_quiet_hours(datetime(2026, 1, 1, 23, 30, tzinfo=tz), start, end))
        self.assertTrue(quiet_hours.is_quiet_hours(datetime(2026, 1, 2, 2, 15, tzinfo=tz), start, end))
        self.assertTrue(quiet_hours.is_quiet_hours(datetime(2026, 1, 2, 6, 59, tzinfo=tz), start, end))
        self.assertFalse(quiet_hours.is_quiet_hours(datetime(2026, 1, 2, 7, 0, tzinfo=tz), start, end))
        self.assertFalse(quiet_hours.is_quiet_hours(datetime(2026, 1, 2, 14, 0, tzinfo=tz), start, end))

    def test_same_day_quiet_window(self) -> None:
        start = time(1, 0)
        end = time(6, 0)
        self.assertTrue(quiet_hours.is_quiet_hours(time(3, 0), start, end))
        self.assertFalse(quiet_hours.is_quiet_hours(time(0, 30), start, end))
        self.assertFalse(quiet_hours.is_quiet_hours(time(6, 0), start, end))

    def test_timezone_fallback_when_tzdata_missing(self) -> None:
        with mock.patch.object(
            quiet_hours,
            "ZoneInfo",
            side_effect=quiet_hours.ZoneInfoNotFoundError("Asia/Singapore"),
        ):
            tz = quiet_hours.resolve_timezone("Asia/Singapore")
            now = datetime(2026, 1, 1, 23, 45, tzinfo=tz)
            self.assertEqual(now.utcoffset().total_seconds(), 8 * 3600)


class TestDiscovery(unittest.TestCase):
    def test_detect_local_subnet_falls_back_when_socket_fails(self) -> None:
        with mock.patch("socket.socket") as mock_sock:
            mock_sock.return_value.__enter__.return_value.connect.side_effect = OSError("no route")
            self.assertEqual(discovery.detect_local_subnet("192.168.0"), "192.168.0")

    def test_identify_cast_device_fallback_order(self) -> None:
        dev = discovery.identify_cast_device(
            "192.168.0.50",
            eureka_fetcher=lambda ip, use_https, tout: "Living Room Hub" if use_https else None,
            cast_name_fetcher=lambda ip, tout: "Should Not Be Called",
        )
        self.assertIsNotNone(dev)
        assert dev is not None
        self.assertEqual(dev.friendly_name, "Living Room Hub")
        self.assertEqual(dev.source, "eureka_https")

        dev2 = discovery.identify_cast_device(
            "192.168.0.51",
            eureka_fetcher=lambda ip, use_https, tout: None,
            cast_name_fetcher=lambda ip, tout: "Bedroom Hub",
        )
        self.assertIsNotNone(dev2)
        assert dev2 is not None
        self.assertEqual(dev2.friendly_name, "Bedroom Hub")
        self.assertEqual(dev2.source, "pychromecast")

    def test_in_memory_ip_cache_avoids_rescan_until_invalidated(self) -> None:
        disc = discovery.NestHubDiscovery("Living Room Display", fallback_subnet_prefix="192.168.0")

        with (
            mock.patch.object(disc, "_candidate_prefixes", return_value=["192.168.0"]),
            mock.patch.object(discovery, "scan_cast_hosts", return_value=["192.168.0.42"]) as scan_mock,
            mock.patch.object(
                discovery,
                "identify_cast_device",
                return_value=discovery.DiscoveredCastDevice("192.168.0.42", "Living Room Display", "eureka_http"),
            ),
        ):
            self.assertEqual(disc.find_target_ip(), "192.168.0.42")
            self.assertEqual(disc.find_target_ip(), "192.168.0.42")
            self.assertEqual(scan_mock.call_count, 1)

            disc.invalidate_cache()
            self.assertEqual(disc.find_target_ip(), "192.168.0.42")
            self.assertEqual(scan_mock.call_count, 2)


class TestDaemonStateMachine(unittest.TestCase):
    def _make_cast(
        self,
        *,
        app_id: str | None = daemon.APP_BACKDROP,
        app_display_name: str = "Backdrop",
        status_text: str = "",
        player_state: str = "IDLE",
        connected: bool = True,
    ) -> SimpleNamespace:
        def _update_status(callback_function=None):
            if callback_function:
                callback_function(True)

        return SimpleNamespace(
            app_id=app_id,
            app_display_name=app_display_name,
            status=SimpleNamespace(status_text=status_text),
            media_controller=SimpleNamespace(status=SimpleNamespace(player_state=player_state)),
            socket_client=SimpleNamespace(
                is_connected=connected,
                receiver_controller=SimpleNamespace(update_status=_update_status),
            ),
            disconnect=mock.Mock(),
            quit_app=mock.Mock(),
        )

    def _make_config(self) -> config.Config:
        return config.Config(
            nest_hub_name="Living Room Display",
            dashboard_url="https://dash.local",
            subnet_prefix="192.168.0",
            quiet_start=time(23, 30),
            quiet_end=time(7, 0),
            timezone="Asia/Singapore",
        )

    def test_classify_cast_state_cases(self) -> None:
        state, _ = daemon.classify_cast_state(self._make_cast(app_id=daemon.APP_BACKDROP))
        self.assertEqual(state, "idle")

        state, _ = daemon.classify_cast_state(self._make_cast(app_id=daemon.APP_DASHCAST))
        self.assertEqual(state, "dashcast")

        state, _ = daemon.classify_cast_state(
            self._make_cast(app_id="233637DE", app_display_name="YouTube")
        )
        self.assertEqual(state, "busy")

        state, _ = daemon.classify_cast_state(
            self._make_cast(app_id=daemon.APP_BACKDROP, player_state="PLAYING")
        )
        self.assertEqual(state, "busy")

        state, _ = daemon.classify_cast_state(
            self._make_cast(app_id=daemon.APP_BACKDROP, status_text="Timer ringing")
        )
        self.assertEqual(state, "busy")

    def test_poll_once_launches_dashcast_when_idle_and_pauses_in_quiet_hours(self) -> None:
        cfg = self._make_config()
        d = daemon.NestHubCastDaemon(cfg)
        fake_cast = self._make_cast(app_id=daemon.APP_BACKDROP)

        daytime = datetime(2026, 1, 2, 12, 0, tzinfo=d.tz)
        nighttime = datetime(2026, 1, 2, 23, 45, tzinfo=d.tz)

        with (
            mock.patch.object(d, "_ensure_connected", return_value=(fake_cast, "192.168.0.42")),
            mock.patch.object(d, "_launch_dashcast", return_value=True) as launch_mock,
        ):
            self.assertEqual(d.poll_once(now=daytime), "cast_launched")
            launch_mock.assert_called_once_with(fake_cast)

        # Simulate DashCast active when entering quiet hours -> quit_app should be called once
        dash_cast = self._make_cast(app_id=daemon.APP_DASHCAST)
        d._cast = dash_cast
        self.assertEqual(d.poll_once(now=nighttime), "quiet_hours")
        dash_cast.quit_app.assert_called_once()
        self.assertIsNone(d._cast)  # Disconnected for quiet hours

    def test_poll_once_pauses_when_media_active(self) -> None:
        cfg = self._make_config()
        d = daemon.NestHubCastDaemon(cfg)
        fake_cast = self._make_cast(app_id="CC32E753", app_display_name="Spotify", player_state="PLAYING")
        daytime = datetime(2026, 1, 2, 15, 0, tzinfo=d.tz)

        with (
            mock.patch.object(d, "_ensure_connected", return_value=(fake_cast, "192.168.0.42")),
            mock.patch.object(d, "_launch_dashcast") as launch_mock,
        ):
            self.assertEqual(d.poll_once(now=daytime), "paused_busy")
            launch_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
