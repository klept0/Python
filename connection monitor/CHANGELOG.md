# Changelog

Notable changes to the connection monitor, newest first. The project has
no version numbers, so entries are grouped by the date they were published.

## 2026-12-30

### Added

- Ookla speed test every 6 hours, with results logged to `speedtest.csv`
- Notifications when download speed stays below the threshold for 2
  consecutive tests, and when it recovers
- `--speedtest` option to run a single speed test on demand
- Latest speed test result in the daily heartbeat notification
- README setup and long-term run instructions for Windows, macOS, and Linux
- This changelog

### Changed

- `gitignore` is now `.gitignore`, so its rules take effect, and it
  covers `speedtest.csv`

## 2026-07-20

Initial release.

### Added

- Outage detection, with each outage logged to `downtime.log`
- Apprise notifications for restored connections, external IP changes,
  and a daily heartbeat
- `--test-notify` option to check the notification setup
- Slower checks during long outages, a single-instance lock, and daily
  log rotation
