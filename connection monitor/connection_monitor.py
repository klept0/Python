#!/usr/bin/env python3
"""
Internet Connection Monitor
----------------------------
Continuously checks internet connectivity and:
  - Logs each outage (start, end, duration) to a dedicated downtime.log
  - Sends an Apprise notification when the connection is restored
  - Detects and notifies on external IP changes (startup, after any
    reconnect, and periodically while connected)
  - Prints a console "still alive" heartbeat and sends one daily
    Apprise heartbeat notification
  - Guards against false alarms from single dropped checks, and backs
    off its check rate during long outages
  - Refuses to run twice at once (single-instance lock)
  - Runs a periodic Ookla speed test, logs results to speedtest.csv, and
    alerts when download or upload stays below your plan for too long

Run a single speed test on demand:
    python connection_monitor.py --speedtest

Setup:
    pip install apprise
    Create apprise_urls.txt next to this script with your real
    notification URL(s), one per line (see apprise_urls.txt for the
    format). Without it, the monitor still runs but sends no notifications.

Run:
    python connection_monitor.py

Test your Apprise config without starting the monitor:
    python connection_monitor.py --test-notify

For long-term use, run it as a background service (see notes at the
bottom of this file for systemd / Task Scheduler / nohup options).
"""

import os
import csv
import glob
import shutil
import socket
import subprocess
import sys
import time
import json
import logging
import signal
import argparse
import urllib.request
import urllib.error
from logging.handlers import TimedRotatingFileHandler
from datetime import datetime, timedelta

import apprise

# ---------------------------------------------------------------------------
# Configuration — edit these to fit your setup
# ---------------------------------------------------------------------------

CHECK_INTERVAL = 5          # seconds between connectivity checks (normal)
SOCKET_TIMEOUT = 3          # seconds to wait for a connection attempt

# How many CONSECUTIVE failed checks are required before an outage is
# declared. Guards against a single blip (busy DNS server, one dropped
# packet) triggering a false "down" -> "restored" notification pair.
# A single successful check always ends an outage immediately.
FAILURE_THRESHOLD = 2

# Once an outage has lasted this long, slow the check interval down to
# OUTAGE_CHECK_INTERVAL. No point hammering the network every 5s during
# a multi-hour ISP outage; this resets back to CHECK_INTERVAL as soon as
# the connection returns.
BACKOFF_AFTER_SECONDS = 60
OUTAGE_CHECK_INTERVAL = 30

# Hosts used to test connectivity. Any one succeeding counts as "online".
# Using multiple hosts avoids false positives if one provider has a hiccup.
PING_HOSTS = [
    ("8.8.8.8", 53),   # Google DNS
    ("1.1.1.1", 53),   # Cloudflare DNS
    ("9.9.9.9", 53),   # Quad9 DNS
]

LOG_FILE = "connection_monitor.log"
LOG_RETENTION_DAYS = 7      # how many rotated daily log files to keep

# A separate log containing ONLY completed downtime events (one line per
# outage: start, end, duration) — nothing else gets written here. This
# one isn't rotated; it's small and worth keeping as a permanent record.
DOWNTIME_LOG_FILE = "downtime.log"

# Only one instance of the monitor should run at a time (e.g. avoids
# duplicate notifications if it's launched both at login and manually).
# Enforced by binding to this local-only port; harmless, never exposed.
SINGLE_INSTANCE_LOCK_PORT = 47563

# Apprise notification URL(s) — loaded from an external file (or env var)
# rather than hardcoded here, since these often contain real secrets
# (email app passwords, API tokens, webhook IDs). Keeping them out of the
# script means they never end up in git history if this file is tracked.
#
# Resolution order:
#   1. apprise_urls.txt next to this script — one URL per line, '#' comments OK
#   2. APPRISE_URLS environment variable — comma-separated
#
# There is no hardcoded fallback — if neither of the above is set up,
# APPRISE_URLS ends up empty and _check_apprise_urls_configured() will
# warn loudly at startup that no notifications will be sent.
#
# Examples of valid URLs:
#   Discord:   discord://webhook_id/webhook_token
#   Telegram:  tgram://bot_token/chat_id
#   Pushover:  pover://user_key@app_token
#   Email:     mailtos://user:app_password@gmail.com
#   ntfy:      ntfy://ntfy.sh/your_topic
# Docs: https://github.com/caronc/apprise#popular-notification-services
APPRISE_URLS_FILE = "apprise_urls.txt"


def _load_apprise_urls() -> list[str]:
    if os.path.exists(APPRISE_URLS_FILE):
        with open(APPRISE_URLS_FILE, "r") as f:
            urls = [
                line.strip() for line in f
                if line.strip() and not line.strip().startswith("#")
            ]
        if urls:
            return urls

    env_urls = os.environ.get("APPRISE_URLS", "")
    if env_urls:
        return [u.strip() for u in env_urls.split(",") if u.strip()]

    return []


APPRISE_URLS = _load_apprise_urls()

# Also send a notification the moment the connection drops (in addition
# to the "restored" notification)? Set True if you want both alerts.
NOTIFY_ON_DROP = False

# Print a "still alive" status line to the console/log at this interval
CONSOLE_HEARTBEAT_INTERVAL = 15 * 60      # 15 minutes

# Send an Apprise heartbeat notification at this interval, so you know
# the monitor itself hasn't silently died or lost power/network.
APPRISE_HEARTBEAT_INTERVAL = 24 * 60 * 60  # 24 hours

# --- External IP change detection -------------------------------------
# How often to re-check your external IP while connected (in addition to
# the check performed on startup and immediately after any reconnect).
IP_CHECK_INTERVAL = 15 * 60   # 15 minutes

# Services to query for your external IP, tried in order until one works.
IP_CHECK_SERVICES = [
    "https://api.ipify.org",
    "https://ifconfig.me/ip",
    "https://icanhazip.com",
]

# Where the last-known IP is persisted, so a change is still detected
# even if the script itself restarts (e.g. after a power outage / reboot).
IP_STATE_FILE = "last_known_ip.json"

# --- Speed test ---------------------------------------------------------
# Uses the official Ookla Speedtest CLI (https://www.speedtest.net/apps/cli).
# Python speedtest libraries undercount badly at gigabit speeds, so the
# native CLI is used instead. If it can't be found, speed tests are skipped.
SPEEDTEST_ENABLED = True
SPEEDTEST_EXE = None              # None = auto-detect (PATH, then winget dir on Windows)
SPEEDTEST_INTERVAL = 6 * 60 * 60  # run a test every 6 hours while connected
SPEEDTEST_FIRST_RUN_DELAY = 5 * 60  # first test 5 minutes after startup
SPEEDTEST_TIMEOUT = 120           # seconds before a hung test is killed

# The speeds you pay for, in Mbps (1000 = 1 Gig). Set either to 0 to skip
# alerts for that direction. A 1 Gbps network port tops out around 940 Mbps.
PLAN_DOWNLOAD_MBPS = 1000
PLAN_UPLOAD_MBPS = 1000
# A test counts as slow when it is below this percentage of the plan speed.
SPEEDTEST_ALERT_PERCENT = 70
# Alert once every test in a row has been slow for at least this long.
# Download and upload are tracked separately; one good test resets the clock.
SPEEDTEST_SLOW_ALERT_AFTER = 60 * 60
# When a test comes back slow, re-test sooner than the normal interval.
SPEEDTEST_RETEST_INTERVAL = 15 * 60

# Every result is appended here as CSV (permanent record, not rotated).
SPEEDTEST_LOG_FILE = "speedtest.csv"

# ---------------------------------------------------------------------------
# Logging setup
# ---------------------------------------------------------------------------

# On Windows, the console often defaults to a legacy codepage (e.g. cp1252)
# that can't render some characters. Force UTF-8 with a safe fallback so
# logging never crashes on an unusual character.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        TimedRotatingFileHandler(
            LOG_FILE, when="midnight", backupCount=LOG_RETENTION_DAYS, encoding="utf-8"
        ),
        logging.StreamHandler(sys.stdout),
    ],
)
log = logging.getLogger("conn_monitor")

# Dedicated downtime-only logger — separate file, separate handler, and
# propagate=False so these lines never also land in the main log/console.
downtime_log = logging.getLogger("conn_monitor.downtime")
downtime_log.setLevel(logging.INFO)
downtime_log.propagate = False
_downtime_handler = logging.FileHandler(DOWNTIME_LOG_FILE, encoding="utf-8")
_downtime_handler.setFormatter(logging.Formatter("%(message)s"))
downtime_log.addHandler(_downtime_handler)


def acquire_instance_lock() -> socket.socket | None:
    """
    Ensure only one copy of the monitor runs at a time. Binds a local-only
    TCP port; if that fails, another instance already holds it. The OS
    releases the port automatically when this process exits (even on a
    crash), so there's no stale lock file to clean up.
    """
    lock_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    lock_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 0)
    try:
        lock_socket.bind(("127.0.0.1", SINGLE_INSTANCE_LOCK_PORT))
        lock_socket.listen(1)
        return lock_socket
    except OSError:
        lock_socket.close()
        return None


class ShutdownSignal(Exception):
    """Raised when the process receives a termination signal (e.g. SIGTERM)."""


def _handle_termination_signal(signum, frame):
    raise ShutdownSignal(signal.Signals(signum).name)


def _install_signal_handlers() -> None:
    # SIGTERM: sent by systemd on `stop`, Docker, `kill <pid>`, etc.
    # Windows doesn't reliably deliver this on Task Scheduler kills, but
    # it's harmless to register and does work for e.g. WSL/Linux setups.
    try:
        signal.signal(signal.SIGTERM, _handle_termination_signal)
    except (AttributeError, ValueError):
        pass


def is_connected() -> bool:
    """Return True if any configured host is reachable."""
    for host, port in PING_HOSTS:
        try:
            with socket.create_connection((host, port), timeout=SOCKET_TIMEOUT):
                return True
        except OSError:
            continue
    return False


def format_duration(delta: timedelta) -> str:
    total_seconds = int(delta.total_seconds())
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    parts = []
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    parts.append(f"{seconds}s")
    return " ".join(parts)


_PLACEHOLDER_MARKERS = ("your_topic_here", "webhook_id", "webhook_token", "user_key@app_token")


def _check_apprise_urls_configured() -> None:
    """Warn at startup if no Apprise URLs are configured, or if a URL still
    looks like the unedited placeholder text from the example file."""
    if not APPRISE_URLS:
        log.warning(
            "No Apprise URLs configured — create '%s' next to this script "
            "(one URL per line) or set the APPRISE_URLS environment variable. "
            "No notifications will be sent until then.",
            APPRISE_URLS_FILE,
        )
        return
    for url in APPRISE_URLS:
        if any(marker in url for marker in _PLACEHOLDER_MARKERS):
            log.warning(
                "APPRISE_URLS still contains a placeholder value (%s) — "
                "replace it with your real notification URL or nothing will be delivered.",
                url,
            )


def send_notification(title: str, body: str) -> None:
    apobj = apprise.Apprise()

    added_any = False
    for url in APPRISE_URLS:
        added = apobj.add(url)
        if not added:
            log.error("Apprise rejected this URL (bad format?): %s", url)
        else:
            added_any = True

    if not added_any:
        log.warning("No valid Apprise URLs configured — skipping notification.")
        return

    try:
        ok = apobj.notify(title=title, body=body)
    except Exception:
        log.exception("Apprise raised an exception while sending notification '%s'", title)
        return

    if ok:
        log.info("Notification sent: %s", title)
    else:
        log.error(
            "Apprise reported failure delivering '%s' — check the URL, "
            "network access to the notification service, and any API "
            "keys/tokens involved.",
            title,
        )


def get_external_ip() -> str | None:
    """Query external services for the current public IP. Returns None on failure."""
    for url in IP_CHECK_SERVICES:
        try:
            with urllib.request.urlopen(url, timeout=5) as resp:
                ip = resp.read().decode().strip()
                if ip:
                    return ip
        except (urllib.error.URLError, OSError, TimeoutError):
            continue
    return None


def load_last_ip() -> str | None:
    """Load the last-known external IP from disk, if it exists."""
    try:
        with open(IP_STATE_FILE, "r") as f:
            data = json.load(f)
            return data.get("ip")
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None


def save_last_ip(ip: str) -> None:
    """Persist the current external IP to disk."""
    try:
        with open(IP_STATE_FILE, "w") as f:
            json.dump({"ip": ip, "updated": datetime.now().isoformat()}, f)
    except OSError as e:
        log.error("Could not save IP state file: %s", e)


def check_for_ip_change(last_ip: str | None, context: str = "") -> str | None:
    """
    Check the current external IP against the last-known one.
    Logs and sends an Apprise notification if it changed.
    Returns the IP that should now be treated as "last known"
    (the current IP if the check succeeded, otherwise the unchanged last_ip).
    """
    current_ip = get_external_ip()
    if current_ip is None:
        log.warning("Could not determine external IP (all lookup services failed).")
        return last_ip

    if last_ip is None:
        log.info("External IP: %s", current_ip)
        save_last_ip(current_ip)
        return current_ip

    if current_ip != last_ip:
        log.warning("External IP changed: %s -> %s%s", last_ip, current_ip,
                     f" ({context})" if context else "")
        send_notification(
            "External IP Address Changed",
            f"Previous IP: {last_ip}\n"
            f"New IP: {current_ip}\n"
            f"Detected: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
            + (f"\nContext: {context}" if context else ""),
        )
        save_last_ip(current_ip)
        return current_ip

    return current_ip


def find_speedtest_exe() -> str | None:
    """Locate the Ookla speedtest CLI. Returns its path, or None if not installed."""
    if SPEEDTEST_EXE:
        return SPEEDTEST_EXE if os.path.exists(SPEEDTEST_EXE) else None
    found = shutil.which("speedtest")
    if found:
        return found
    # winget installs add a PATH entry that only new shells see, so also
    # look in the winget package folder directly.
    local = os.environ.get("LOCALAPPDATA", "")
    matches = glob.glob(os.path.join(
        local, "Microsoft", "WinGet", "Packages", "Ookla.Speedtest.CLI*", "speedtest.exe"))
    return matches[0] if matches else None


def speedtest_install_hint() -> str:
    """How to install the Ookla CLI on the current operating system."""
    if sys.platform == "win32":
        return "Install with: winget install Ookla.Speedtest.CLI"
    if sys.platform == "darwin":
        return "Install with: brew tap teamookla/speedtest && brew install speedtest"
    return "Install it from https://www.speedtest.net/apps/cli"


def run_speedtest() -> dict | None:
    """
    Run one Ookla speed test. Returns a dict with download/upload in Mbps,
    ping, jitter, packet loss, server and result URL — or None on failure.
    Every successful result is appended to SPEEDTEST_LOG_FILE.
    """
    exe = find_speedtest_exe()
    if exe is None:
        log.warning("Speedtest CLI not found. %s", speedtest_install_hint())
        return None

    log.info("Running speed test...")
    # Don't flash a console window when running under pythonw / Task Scheduler.
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            [exe, "--accept-license", "--accept-gdpr", "-f", "json"],
            capture_output=True, text=True, timeout=SPEEDTEST_TIMEOUT,
            creationflags=creationflags,
        )
    except subprocess.TimeoutExpired:
        log.error("Speed test timed out after %ss.", SPEEDTEST_TIMEOUT)
        return None
    except OSError as e:
        log.error("Could not run speed test: %s", e)
        return None

    # Output may include non-JSON lines (license banner); use the result line.
    data = None
    for line in proc.stdout.splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if obj.get("type") == "result":
                data = obj
    if data is None:
        log.error("Speed test failed (exit %s): %s", proc.returncode,
                  (proc.stderr or proc.stdout).strip()[-300:])
        return None

    # Ookla reports bandwidth in bytes/second.
    result = {
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "download_mbps": round(data["download"]["bandwidth"] * 8 / 1_000_000, 1),
        "upload_mbps": round(data["upload"]["bandwidth"] * 8 / 1_000_000, 1),
        "ping_ms": round(data["ping"]["latency"], 1),
        "jitter_ms": round(data["ping"]["jitter"], 1),
        "packet_loss": data.get("packetLoss", ""),
        "server": f'{data["server"]["name"]} ({data["server"]["location"]})',
        "result_url": data.get("result", {}).get("url", ""),
    }
    # The CLI occasionally reports a nonsensical negative bandwidth.
    if result["download_mbps"] < 0 or result["upload_mbps"] < 0:
        log.error("Speed test returned an invalid result (down %s, up %s Mbps); ignoring it.",
                  result["download_mbps"], result["upload_mbps"])
        return None

    log.info(
        "Speed test: down %.1f Mbps%s | up %.1f Mbps%s | ping %.1f ms | server %s",
        result["download_mbps"], percent_of_plan(result["download_mbps"], PLAN_DOWNLOAD_MBPS),
        result["upload_mbps"], percent_of_plan(result["upload_mbps"], PLAN_UPLOAD_MBPS),
        result["ping_ms"], result["server"],
    )

    try:
        new_file = not os.path.exists(SPEEDTEST_LOG_FILE)
        with open(SPEEDTEST_LOG_FILE, "a", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=list(result.keys()))
            if new_file:
                writer.writeheader()
            writer.writerow(result)
    except OSError as e:
        log.error("Could not write speed test log: %s", e)

    return result


def percent_of_plan(speed: float, plan: float) -> str:
    """Text such as ' (92% of 1000 Mbps plan)', or '' if no plan speed is set."""
    return f" ({round(100 * speed / plan)}% of {plan} Mbps plan)" if plan else ""


def format_speed(result: dict) -> str:
    return (
        f"Download: {result['download_mbps']} Mbps"
        f"{percent_of_plan(result['download_mbps'], PLAN_DOWNLOAD_MBPS)}\n"
        f"Upload: {result['upload_mbps']} Mbps"
        f"{percent_of_plan(result['upload_mbps'], PLAN_UPLOAD_MBPS)}\n"
        f"Ping: {result['ping_ms']} ms (jitter {result['jitter_ms']} ms)\n"
        f"Server: {result['server']}\n"
        f"Result: {result['result_url']}"
    )


class SlowSpeedTracker:
    """Tracks how long one direction has been continuously below plan."""

    def __init__(self, label: str, key: str, plan_mbps: float):
        self.label = label
        self.key = key
        self.minimum = plan_mbps * SPEEDTEST_ALERT_PERCENT / 100
        self.reset()

    def reset(self) -> None:
        self.slow_since = None  # time.monotonic() of the first slow test
        self.slow_tests = 0
        self.alert_sent = False

    @property
    def is_slow(self) -> bool:
        return self.slow_since is not None

    def update(self, result: dict, now: float) -> None:
        """Record a test result, and notify on sustained slowness or recovery."""
        if result[self.key] >= self.minimum:
            if self.alert_sent:
                send_notification(f"Internet {self.label} Speed Recovered", format_speed(result))
            self.reset()
            return

        if self.slow_since is None:
            self.slow_since = now
        self.slow_tests += 1
        elapsed = now - self.slow_since
        slow_for = format_duration(timedelta(seconds=elapsed))
        log.warning("%s below %g Mbps for %s (%d consecutive slow tests).",
                    self.label, self.minimum, slow_for, self.slow_tests)
        if elapsed >= SPEEDTEST_SLOW_ALERT_AFTER and not self.alert_sent:
            send_notification(
                f"Internet {self.label} Speed Below Plan",
                f"{self.label} has been below {self.minimum:g} Mbps "
                f"({SPEEDTEST_ALERT_PERCENT}% of plan) for {slow_for}, "
                f"across {self.slow_tests} consecutive tests.\n" + format_speed(result),
            )
            self.alert_sent = True


def main() -> None:
    lock = acquire_instance_lock()
    if lock is None:
        log.error(
            "Another instance of the monitor appears to already be running "
            "(port %d is in use) — exiting.",
            SINGLE_INSTANCE_LOCK_PORT,
        )
        return
    _install_signal_handlers()

    log.info("Starting internet connection monitor (interval: %ss)", CHECK_INTERVAL)
    _check_apprise_urls_configured()

    connected = is_connected()
    log.info("Initial status: %s", "CONNECTED" if connected else "DISCONNECTED")
    outage_start = None if connected else datetime.now()
    consecutive_failures = 0

    send_notification(
        "Connection Monitor Started",
        f"Monitor started at {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}.\n"
        f"Initial status: {'CONNECTED' if connected else 'DISCONNECTED'}",
    )

    # External IP tracking — load whatever was last seen (survives restarts),
    # then check it now if we're online.
    last_ip = load_last_ip()
    if connected:
        last_ip = check_for_ip_change(last_ip, context="startup")
    last_ip_check = time.monotonic()

    # Heartbeat / stats tracking
    monitor_start = datetime.now()
    outage_count = 0
    total_downtime = timedelta()
    last_console_heartbeat = time.monotonic()
    last_apprise_heartbeat = time.monotonic()

    # Speed test tracking
    if SPEEDTEST_ENABLED and find_speedtest_exe() is None:
        log.warning("Speedtest CLI not found — speed tests disabled. %s",
                    speedtest_install_hint())
    next_speedtest = time.monotonic() + SPEEDTEST_FIRST_RUN_DELAY
    last_speed_result = None
    speed_trackers = [
        SlowSpeedTracker("Download", "download_mbps", PLAN_DOWNLOAD_MBPS),
        SlowSpeedTracker("Upload", "upload_mbps", PLAN_UPLOAD_MBPS),
    ]

    try:
        while True:
            # Back off the check rate during a long-confirmed outage —
            # no need to hammer the network every 5s for hours on end.
            sleep_for = CHECK_INTERVAL
            if not connected and outage_start is not None:
                if (datetime.now() - outage_start).total_seconds() >= BACKOFF_AFTER_SECONDS:
                    sleep_for = OUTAGE_CHECK_INTERVAL
            time.sleep(sleep_for)

            raw_connected = is_connected()
            if raw_connected:
                consecutive_failures = 0
            else:
                consecutive_failures += 1

            if connected and consecutive_failures >= FAILURE_THRESHOLD:
                # Confirmed down (not just a single blip)
                outage_start = datetime.now()
                log.warning(
                    "Connection LOST at %s (after %d consecutive failed checks)",
                    outage_start.strftime("%Y-%m-%d %H:%M:%S"),
                    consecutive_failures,
                )
                if NOTIFY_ON_DROP:
                    send_notification(
                        "Internet Connection Lost",
                        f"Connection dropped at {outage_start.strftime('%Y-%m-%d %H:%M:%S')}",
                    )
                connected = False
                # Time spent offline shouldn't count as time below plan.
                for tracker in speed_trackers:
                    if not tracker.alert_sent:
                        tracker.reset()

            elif not connected and raw_connected:
                # A single successful check is enough to confirm restoration
                outage_end = datetime.now()
                duration = outage_end - outage_start
                msg = (
                    f"Connection restored: {outage_end.strftime('%Y-%m-%d %H:%M:%S')}\n"
                    f"Down since: {outage_start.strftime('%Y-%m-%d %H:%M:%S')}\n"
                    f"Total downtime: {format_duration(duration)}"
                )
                log.info(msg.replace("\n", " | "))
                downtime_log.info(
                    "Down: %s  ->  %s  |  Duration: %s",
                    outage_start.strftime("%Y-%m-%d %H:%M:%S"),
                    outage_end.strftime("%Y-%m-%d %H:%M:%S"),
                    format_duration(duration),
                )
                send_notification("Internet Connection Restored", msg)
                outage_count += 1
                total_downtime += duration
                outage_start = None
                connected = True

                # IP can change while offline (DHCP re-lease, ISP hiccup,
                # router reboot, power outage) — check right away.
                last_ip = check_for_ip_change(last_ip, context="after reconnect")
                last_ip_check = time.monotonic()

            # --- Console "still alive" heartbeat -----------------------
            now_mono = time.monotonic()
            if now_mono - last_console_heartbeat >= CONSOLE_HEARTBEAT_INTERVAL:
                uptime = datetime.now() - monitor_start
                log.info(
                    "[OK] Monitor alive | status: %s | running: %s | outages: %d | total downtime: %s",
                    "CONNECTED" if connected else "DISCONNECTED",
                    format_duration(uptime),
                    outage_count,
                    format_duration(total_downtime),
                )
                last_console_heartbeat = now_mono

            # --- Daily Apprise heartbeat ---------------------------------
            if now_mono - last_apprise_heartbeat >= APPRISE_HEARTBEAT_INTERVAL:
                uptime = datetime.now() - monitor_start
                heartbeat_msg = (
                    f"Monitor has been running for {format_duration(uptime)}.\n"
                    f"Current status: {'CONNECTED' if connected else 'DISCONNECTED'}\n"
                    f"Outages so far: {outage_count}\n"
                    f"Total downtime so far: {format_duration(total_downtime)}"
                )
                if last_speed_result:
                    heartbeat_msg += (
                        f"\nLast speed test ({last_speed_result['timestamp']}): "
                        f"{last_speed_result['download_mbps']} down / "
                        f"{last_speed_result['upload_mbps']} up Mbps"
                    )
                log.info("Sending daily heartbeat notification.")
                send_notification("Connection Monitor Heartbeat", heartbeat_msg)
                last_apprise_heartbeat = now_mono

            # --- Periodic external IP check ------------------------------
            if connected and (now_mono - last_ip_check >= IP_CHECK_INTERVAL):
                last_ip = check_for_ip_change(last_ip, context="routine check")
                last_ip_check = now_mono

            # --- Periodic speed test -------------------------------------
            # Runs synchronously: connectivity checks pause for the ~30s
            # test, which also keeps a saturated link from looking "down".
            if SPEEDTEST_ENABLED and connected and now_mono >= next_speedtest:
                result = run_speedtest()
                if result is not None:
                    last_speed_result = result
                    for tracker in speed_trackers:
                        tracker.update(result, now_mono)
                any_slow = any(tracker.is_slow for tracker in speed_trackers)
                next_speedtest = time.monotonic() + (
                    SPEEDTEST_RETEST_INTERVAL if any_slow else SPEEDTEST_INTERVAL)

    except KeyboardInterrupt:
        log.info("Monitor stopped by user (Ctrl+C).")
    except ShutdownSignal as e:
        log.info("Monitor stopped by system signal (%s).", e)
    finally:
        lock.close()
        log.info("Monitor exiting.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Internet connection monitor with Apprise notifications.")
    parser.add_argument(
        "--test-notify",
        action="store_true",
        help="Send a single test Apprise notification using APPRISE_URLS, then exit "
             "(does not start the monitor or require the instance lock).",
    )
    parser.add_argument(
        "--speedtest",
        action="store_true",
        help="Run one speed test, log it to the CSV, print the result, then exit "
             "(add --notify to also send it as a notification).",
    )
    parser.add_argument("--notify", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()

    if args.speedtest:
        res = run_speedtest()
        if res is None:
            sys.exit(1)
        print(format_speed(res))
        if args.notify:
            send_notification("Speed Test Result", format_speed(res))
    elif args.test_notify:
        log.info("Running notification test...")
        _check_apprise_urls_configured()
        send_notification(
            "Connection Monitor Test",
            f"This is a test notification sent at {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}. "
            f"If you received this, Apprise is configured correctly.",
        )
    else:
        main()

# ---------------------------------------------------------------------------
# Running this persistently
# ---------------------------------------------------------------------------
# Linux (systemd) — create /etc/systemd/system/conn-monitor.service:
#
#   [Unit]
#   Description=Internet Connection Monitor
#   After=network.target
#
#   [Service]
#   ExecStart=/usr/bin/python3 /path/to/connection_monitor.py
#   Restart=always
#   WorkingDirectory=/path/to/
#
#   [Install]
#   WantedBy=multi-user.target
#
# Then: sudo systemctl enable --now conn-monitor
#
# Note: apprise_urls.txt, downtime.log, connection_monitor.log, and
# last_known_ip.json are all read/written using relative paths, so
# whatever runs this script needs its working directory set to the
# script's folder (the systemd unit above does this via WorkingDirectory).
#
# Linux/Mac (quick and dirty): nohup python3 connection_monitor.py &
#
# Windows: use Task Scheduler with trigger "At log on", action running
# pythonw.exe connection_monitor.py, or wrap it as a service with NSSM.
