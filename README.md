# apt-modernize-fix

**A Python script that fixes the mess left by `apt modernize-sources` on Debian, Ubuntu, and derivatives.**

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.6+](https://img.shields.io/badge/python-3.6%2B-blue.svg)](https://www.python.org/)
[![Tested on](https://img.shields.io/badge/tested%20on-Debian%20Sid%20%7C%20SpiralLinux%20%7C%20Ubuntu%2024.04-green)](#compatibility)

---

## The Problem

`apt modernize-sources` was introduced to convert legacy `.list` files to the
new DEB822 `.sources` format. In practice it consistently causes three distinct
problems:

1. **Duplicate repositories** — The old `.list` file is not removed or emptied
   after conversion, so APT sees the same repository twice and emits
   *"configured multiple times"* warnings on every `apt update`.

2. **Backup files read as active sources** — The `.bak`, `.save`, and `.orig`
   files left by the conversion land inside `/etc/apt/sources.list.d/` — the
   same directory APT scans for active sources. APT ignores them silently but
   they create confusion and can cause unexpected behaviour.

3. **Missing `Architectures:` on third-party repos** — When i386 is enabled
   on the system (required by WineHQ, Steam, and others), `modernize-sources`
   converts third-party `.list` lines but strips the `arch=amd64` option.
   APT then tries to fetch i386 package lists from repositories that do not
   publish them (Chrome, Firefox, Brave, Docker, VSCode, etc.) and prints a
   wall of *"doesn't support architecture 'i386'"* notices on every update.

---

## What This Script Does

Runs in 12 clearly logged steps:

| Step | Action |
|------|--------|
| 1 | Copies `/etc/apt/sources.list` + `sources.list.d/*` to `~/apt-sources-fix/` (safe working area) |
| 2 | Reads and parses all active files (`.list` and `.sources`) |
| 3 | Moves `.bak` / `.save` / `.orig` / `.disabled` files out of the APT directory |
| 4 | Detects duplicate URIs across different files |
| 5 | Checks whether `sources.list` entries are already covered by `.sources` files |
| 6 | Resolves duplicates by commenting out the losers (`.sources` wins over `.list`) |
| 7 | Adds `Architectures: amd64` (or your native arch) to ~20 known third-party repos |
| 8 | Prints a full summary of every change before writing anything |
| 9 | Creates a timestamped backup of `/etc/apt/` in `~/apt-sources-backup/` |
| 10 | Writes corrected files to the working area |
| 11 | Returns corrected files to `/etc/apt/` with `sudo cp` |
| 12 | Runs `apt-get update` and classifies the output (clean / warnings / arch issues / errors) |

Nothing is deleted — duplicates are **commented out**, backups are **archived**,
and a full system backup is taken **before** any file is written.

---

## Supported Third-Party Repositories

The following repositories are automatically fixed for missing `Architectures:`:

- Mozilla (Firefox)
- Brave Browser
- WineHQ
- Google Chrome
- Microsoft (VSCode, Edge, Teams)
- Docker
- PostgreSQL
- HashiCorp
- Google Cloud SDK
- MongoDB
- NodeSource
- Yarn
- packagecloud.io
- VirtualBox
- Kubernetes
- TeamViewer
- ntop
- Grafana
- PHP (sury.org — Debian)

If you have a repository not on this list that still produces i386 errors,
add a regex pattern to `NO_I386_PATTERNS` at the top of the script and
re-run it.

---

## Usage

```bash
# Preview all changes without writing anything (recommended first run)
sudo python3 fix_apt_sources.py --dry-run --verbose

# Apply all fixes
sudo python3 fix_apt_sources.py

# Specify architecture manually (default: auto-detected via dpkg)
sudo python3 fix_apt_sources.py --arch amd64

# Apply without creating a system backup (not recommended)
sudo python3 fix_apt_sources.py --no-backup
```

### Options

| Flag | Description |
|------|-------------|
| `--dry-run` | Show all planned changes without modifying any file |
| `--verbose` / `-v` | Print per-file details for every change |
| `--arch ARCH` | Override native architecture (default: `dpkg --print-architecture`) |
| `--no-backup` | Skip the system backup step |

---

## Requirements

- Python 3.6 or later (no external dependencies — stdlib only)
- `sudo` / root access
- Debian, Ubuntu, or any APT-based derivative

---

## Compatibility

Tested on:

- SpiralLinux (Debian Sid base)
- Debian Sid (unstable)
- Ubuntu 24.04 LTS (Noble)
- Ubuntu 25.04 (Plucky)

Should work on any APT-based distribution that uses
`/etc/apt/sources.list` and `/etc/apt/sources.list.d/`.

---

## Files Created

| Path | Purpose |
|------|---------|
| `~/apt-sources-fix/` | Working copy of all APT source files |
| `~/apt-sources-backup/TIMESTAMP/` | Full backup of `/etc/apt/` before changes |
| `~/apt-sources-backup/neutralized_backups/` | `.bak`/`.save` files removed from APT directory |

---

## Background

`apt modernize-sources` was designed to migrate the legacy one-line-per-repo
`.list` format to the newer multi-field DEB822 `.sources` format. The
conversion logic has known deficiencies: it does not remove the original
`.list` files, it places backup files inside the active sources directory,
and it does not preserve `arch=` restrictions when converting third-party
repository entries. This script was written to fix all three issues
automatically on real systems where the command had already been run.

---

## License

[MIT](LICENSE) — Copyright © 2026 [LogoJorge](https://github.com/LogoJorge)
