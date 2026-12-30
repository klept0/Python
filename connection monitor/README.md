# Internet Connection Monitor

Watches your internet connection, logs outages, tracks your external IP,
and notifies you via [Apprise](https://github.com/caronc/apprise) when
things change. Runs on Windows, macOS, and Linux.

## Features

- Detects outages and restorations, with a 2-consecutive-failure threshold
  to avoid false alarms from a single dropped check
- Logs every completed outage to `downtime.log` (start, end, duration)
- Sends an Apprise notification when the connection is restored
- Detects external IP changes (on startup, right after any reconnect, and
  every 15 min while connected) and notifies if it changes
- Console "still alive" status every 15 min + one daily Apprise heartbeat
- Backs off its check interval during long outages instead of polling
  every 5 seconds for hours
- Runs an Ookla speed test every 6 hours, logs results to `speedtest.csv`,
  and notifies when download or upload stays below your plan for too long
- Refuses to run two copies at once
- Rotates its main log daily, keeping 7 days

## Setup

You need Python 3.10 or newer. The commands below use `python`; on macOS
and Linux, use `python3` if `python` isn't available.

```bash
python -m pip install apprise
```

If pip reports an "externally managed environment" (common on newer Linux
distros and Homebrew Python), install into a virtual environment and run
the script with that environment's Python:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install apprise
```

### Speed test CLI (optional)

Speed tests need the official
[Ookla Speedtest CLI](https://www.speedtest.net/apps/cli). Without it,
they are skipped and everything else still works.

**Windows**

```powershell
winget install Ookla.Speedtest.CLI
```

**macOS** (Homebrew)

```bash
brew tap teamookla/speedtest
brew install speedtest
```

**Debian / Ubuntu**

```bash
curl -s https://packagecloud.io/install/repositories/ookla/speedtest-cli/script.deb.sh | sudo bash
sudo apt-get install speedtest
```

**Fedora / RHEL**

```bash
curl -s https://packagecloud.io/install/repositories/ookla/speedtest-cli/script.rpm.sh | sudo bash
sudo yum install speedtest
```

For other systems, download the CLI from the Ookla page and put
`speedtest` on your `PATH`, or set `SPEEDTEST_EXE` in the script to its
full path.

The Python `speedtest-cli` package is a different tool that can also
install a `speedtest` command. It won't work here, so make sure the Ookla
one is found first.

### Notifications

Create `apprise_urls.txt` in the same folder as the script — one
notification URL per line, `#` for comments. See the file for examples
(Discord, Telegram, Pushover, email, ntfy, etc.). Full URL format docs:
https://github.com/caronc/apprise#popular-notification-services

Alternatively, set the `APPRISE_URLS` environment variable
(comma-separated) instead of using the file.

Without either, the monitor still runs and logs normally — it just won't
send any notifications, and it'll warn you about that on startup.

## Usage

```bash
# Start monitoring
python connection_monitor.py

# Test your Apprise setup without starting the monitor
python connection_monitor.py --test-notify

# Run one speed test, log it, and print the result
python connection_monitor.py --speedtest
```

Stop with `Ctrl+C`.

## Files it creates

| File | Contents |
|---|---|
| `connection_monitor.log` | Full activity log (rotates daily, 7-day retention) |
| `downtime.log` | One line per completed outage — nothing else |
| `speedtest.csv` | One row per speed test (permanent, not rotated) |
| `last_known_ip.json` | Last-seen external IP, so changes are still caught after a restart |
| `apprise_urls.txt` | Your notification URLs (you create this — keep it out of git) |

## Configuration

All settings are constants near the top of the script — check interval,
failure threshold, heartbeat intervals, IP check interval/services, log
retention, and the single-instance lock port. Restart the monitor after
changing them.

### Plan speed alerts

Set these to match the plan you pay for:

| Setting | Default | Meaning |
|---|---|---|
| `PLAN_DOWNLOAD_MBPS` | `1000` | Download speed of your plan (1000 = 1 Gig) |
| `PLAN_UPLOAD_MBPS` | `1000` | Upload speed of your plan |
| `SPEEDTEST_ALERT_PERCENT` | `70` | A test is slow when it is below this percentage of the plan |
| `SPEEDTEST_SLOW_ALERT_AFTER` | `60 * 60` | Seconds of consecutive slow tests before you get a message |
| `SPEEDTEST_RETEST_INTERVAL` | `15 * 60` | Seconds between tests while speed is slow |

With the defaults, you get a message once every test for an hour has been
below 700 Mbps, and another when speed recovers. Download and upload are
tracked separately, and one good test resets the clock. Set a plan speed
to `0` to turn off alerts for that direction.

## Running it long-term

Whatever runs the script needs its working directory set to the script's
folder, since `apprise_urls.txt` and the log/state files use relative
paths.

- **Windows:** Task Scheduler, with an "At log on" trigger, `pythonw.exe`
  as the program, `connection_monitor.py` as the argument, and the
  script's folder as "Start in"
- **Linux:** a systemd service (example unit in the comment block at the
  bottom of `connection_monitor.py`)
- **macOS / Linux, quick option:** run this from the script's folder. It
  does not restart after a reboot:

  ```bash
  nohup python3 connection_monitor.py >/dev/null 2>&1 &
  ```

## Security note

`apprise_urls.txt` can contain real secrets (app passwords, API tokens).
Don't commit it — add it to `.gitignore` (a starter one is included).

## Changelog

See [CHANGELOG.md](CHANGELOG.md).
