# Nest Hub Keep-Alive Cast Daemon (iSH / Alpine Linux on iPadOS)

A lightweight, mDNS-free Python keep-alive daemon built for the **iSH Shell** app (Alpine Linux on iPadOS). It automatically discovers your **Google Nest Hub (2nd Gen)** on the local LAN—no static IP or router DHCP reservation required—and keeps a web dashboard pinned via **DashCast**.

---

## Key Features

- **Zero mDNS / Zeroconf discovery** (works around iPadOS multicast restrictions inside iSH):
  1. Auto-detects the local `/24` subnet from the active interface (falling back to `SUBNET_PREFIX` in `.env`, e.g. `192.168.0`).
  2. Runs a fast parallel TCP port `8009` scan across `.1`–`.254` (`ThreadPoolExecutor`, 50 workers, `0.4s` timeout).
  3. Identifies each Cast host via `http://<ip>:8008/setup/eureka_info` (with automatic fallback to HTTPS `:8443/setup/eureka_info` and `pychromecast.get_chromecast_from_host`) and matches `NEST_HUB_NAME`.
  4. Caches the matched IP in memory and only re-scans if connecting to the cached IP fails.
- **Keep-alive polling (every 45 seconds)**:
  - Relaunches **DashCast** (`84912283`) with `force=True` whenever the Nest Hub returns to **Backdrop / Ambient** (`E8C28D3C`) or disconnects.
- **Smart pause on active usage**:
  - Automatically pauses re-casting while active media (YouTube, Spotify, music/video playback), other Cast apps, alarms, or timers are active.
- **Quiet hours for native night clock**:
  - Configurable quiet window (default `23:30`–`07:00` in `Asia/Singapore`) that releases DashCast and lets the Nest Hub dim into its built-in night clock.
- **Minimal dependencies**:
  - Uses Python's standard library for `.env` loading, parallel socket scanning, `eureka_info` HTTP queries, and timezone handling—only `pychromecast` is installed via `pip`.

---

## Project Layout

| File | Purpose |
| --- | --- |
| `daemon.py` | Main keep-alive polling loop, Cast state classifier, DashCast launcher, and CLI (`--scan-only`, `--once`). |
| `discovery.py` | Parallel TCP/8009 `/24` subnet scanner, `eureka_info` / `pychromecast` name lookup, and in-memory IP cache. |
| `config.py` | Zero-dependency `.env` parser and typed config validation. |
| `quiet_hours.py` | Timezone-aware quiet-hours logic (supports overnight wrap-around and `Asia/Singapore` fallback). |
| `.env.example` | Configuration template. |
| `requirements.txt` | Minimal pip requirements (`pychromecast`). |
| `tests/test_daemon.py` | Unit tests covering discovery, caching, quiet hours, and Cast state transitions. |

---

## Setup in iSH Shell (Alpine Linux on iPadOS)

### 1. Install Alpine system packages

Pre-installing `py3-cryptography` and `py3-protobuf` via `apk` avoids compiling heavy Rust/C extensions inside iSH's x86 emulator:

```sh
apk update
apk add python3 py3-pip py3-cryptography py3-protobuf tzdata
```

> **Note:** `tzdata` provides full IANA timezone support for `Asia/Singapore` (if omitted, the daemon still falls back to fixed `UTC+08:00` for `Asia/Singapore`).

### 2. Install `pychromecast` (reusing Alpine's prebuilt packages)

Create a virtual environment with `--system-site-packages` so `pip` inherits `py3-cryptography` and `py3-protobuf` from Alpine instead of building them from source:

```sh
cd nest-hub-cast-daemon
python3 -m venv --system-site-packages .venv
. .venv/bin/activate
pip install --no-build-isolation -r requirements.txt
```

*(Alternatively, if you prefer not to use a venv on Alpine 3.18+, run `pip3 install --break-system-packages --no-build-isolation -r requirements.txt`.)*

### 3. Configure `.env`

Copy `.env.example` to `.env` and edit it with your Nest Hub's exact friendly name and dashboard URL:

```sh
cp .env.example .env
vi .env
```

Example `.env`:

```dotenv
NEST_HUB_NAME="Living Room Display"
DASHBOARD_URL="https://your-dashboard.example.com"
SUBNET_PREFIX="192.168.0"

QUIET_START="23:30"
QUIET_END="07:00"
TIMEZONE="Asia/Singapore"

POLL_INTERVAL_SECONDS="45"
SCAN_WORKERS="50"
SCAN_TIMEOUT_SECONDS="0.4"
LOG_LEVEL="INFO"
```

### 4. Verify auto-discovery (no mDNS)

Run `--scan-only` to confirm the parallel scanner finds your Nest Hub and prints its exact friendly name:

```sh
python3 daemon.py --scan-only
```

Example output:

```text
Discovered 1 Cast device(s):
  - Living Room Display (192.168.0.42) [eureka_http]
```

Test a single poll cycle before running continuously:

```sh
python3 daemon.py --once
```

### 5. Run the daemon continuously in iSH

Foreground:

```sh
python3 daemon.py
```

Background (with log file):

```sh
nohup python3 daemon.py > daemon.log 2>&1 &
tail -f daemon.log
```

#### Keeping iSH alive in the background on iPadOS

iPadOS suspends background terminal apps after a short period unless location keep-alive is enabled inside iSH. If you want the daemon to stay active while iSH is in the background:

1. In iPadOS **Settings → Privacy & Security → Location Services → iSH**, set access to **Always**.
2. In iSH, start the silent location reader before launching the daemon:

```sh
cat /dev/location > /dev/null &
nohup python3 daemon.py > daemon.log 2>&1 &
```

---

## Troubleshooting

- **Scanner finds 0 devices**:
  - Ensure your iPad and Nest Hub are on the same Wi-Fi VLAN/subnet (not guest Wi-Fi with AP/client isolation).
  - Verify `SUBNET_PREFIX` in `.env` matches the first three octets of your LAN (e.g. `192.168.1`), especially if a VPN or iCloud Private Relay alters the default route.
  - On slower Wi-Fi networks, increase `SCAN_TIMEOUT_SECONDS` from `0.4` to `0.6`.
- **`pip` tries to compile `protobuf` or `cryptography` in iSH**:
  - Make sure you installed `py3-cryptography` and `py3-protobuf` via `apk add` **and** created the venv with `--system-site-packages`.
  - Check which versions Alpine provides:
    ```sh
    python3 -c "import cryptography, google.protobuf; print(cryptography.__version__, google.protobuf.__version__)"
    ```
- **Running unit tests**:
  ```sh
  python3 -m unittest discover -s tests -v
  ```
