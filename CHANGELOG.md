# Changelog

All notable changes to **`mdamn`** (`mdamn.py`) will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [18.3.1] - 2026-12-25

### Changed
- **Dynamic Full-Width Layout**: Removed hardcoded `104`-column outer width cap in `render_zero_trust_static()` so `mdamn -z` adapts dynamically to full terminal width.

---

## [18.3.0] - 2026-12-25

### Added & Hardened
- **Zero Trust Read-Only Storage Check (`-z` / `--zero-trust`)**: Added `collect_storage_zero_trust()` and `render_zero_trust_static()` running strictly unprivileged without silent `sudo` escalation (verifies active MDADM array health, `degraded`/`mismatch_cnt`, `sync_action`, and `/etc/mdadm/mdadm.conf` permissions; supports `--json`).
- **Zero Trust Subprocess Hardening**: Eliminated `shell=True` in `run()` (using `shlex.split` argv lists with explicit `timeout=15`) and `action_smart_test()` (explicit argv list), passing `nclear-check -z` with 0 findings.

---

## [18.2.1] - 2026-12-20

### Added
- **Root Symmetric Bottom Border (`ncrush` v1.5.0 — `╰─⠋───⬡─╯`)**: Permanently anchored a border-toned Braille heartbeat (`⠋..⠏`, static dim `⠋` in `-s` mode) at bottom-left `chars[1]` (`+1` from `╰`) mirrored with the bottom-right `⬡`/`⬢` signature at `chars[-2]` (`-1` from `╯`) across both `render_junction_line()` and `make_box()`, pulsing both cells atomically in `read_key_pulsed()`.

---

## [18.2.0] - 2026-12-20

### Added & Fixed
- **`ncrush` v1.4.0 Unix / Emacs / `less` / Vim Navigation**:
  - Viewport-aware full-page (`v`, `Ctrl+V`, `Ctrl+F`, `PgDn` and `V`, `Alt+V`, `Ctrl+B`, `PgUp`) and half-page (`d`/`Ctrl+D`, `u`/`Ctrl+U` in L0; `Ctrl+D`/`Ctrl+U` in L1) scrolling.
  - Top/bottom jumps (`g`/`Home`/`<`, `G`/`End`/`>`), Emacs line stepping (`Ctrl+N`/`Ctrl+P`), `Ctrl+L` Emacs recenter-top-bottom (`center → top → bottom`) + full clean redraw (`\033[2J\033[H`), and boxed `?` Keybindings Reference overlay.
- **Border-Suffix Guard in `find_ncrush_marker()`**: Constrained marker detection strictly to trailing box border signatures (`─⬡─╯`, `─⬢─╯`, `-⬡-+`, `-⬢-+`) so body/footer glyphs can never be accidentally pulsed.

---

## [18.1.0] - 2026-12-19

### Changed
- **`nclear` (VISIBILITY) Audit-Grade Documentation Standard**:
  - Added `# SPDX-License-Identifier: GPL-3.0-or-later` and a full plain-text Module Header Contract (purpose, Security & Trust Boundaries, and Exit Codes) to `mdamn.py`.
  - Documented 100% of top-level functions (80/80) with strict plain-text 7-tag contracts (`Input:` with `Parameters:` + `External Sources:`, concrete `Objective:`, `Output:` with `Return:` + `Side Effects:`, and realistic literal `Example Output:`) and 100% of inner helpers/closures (6/6), with zero Sphinx/RST/Markdown markup noise.
  - Added numbered `# Step N:` phase walkthrough headers inside every long function (>40 lines) and explicit fail-open/fail-closed justification comments inside all 8 broad `except` handlers.
  - Zero behavioral or logic changes verified against `nclear-check` (100% PASS).

---

## [18.0.2] - 2026-12-18

### Fixed
- **macOS `Terminal.app` 256-Color Pulse Fallback (`ncrush` v1.2.0)**: Added `supports_truecolor()` so non-truecolor terminals (`Apple_Terminal`, 256-color TTYs) render the breathing `⬡`/`⬢` signature using exact 256-color grayscale indices (`234..239` dark / `248..254` light) instead of 24-bit `38;2;r;g;b` SGR escapes.
- **`tmux` / GNU `screen` Theme Detection (`ncrush` v1.2.0)**: Added instant `NCRUSH_THEME=light|dark` env override, skipped bare OSC 11 under GNU `screen` (`STY`) to eliminate 120ms stalls, and capped OSC 11 waits to 40ms under `tmux` (`TMUX`) before falling back to `COLORFGBG`.

---

## [18.0.1] - 2026-12-18

### Changed
- **Live Braille Progress Spinners (`ncrush` v1.1.0)**:
  - Replaced static startup (`Scanning RAID & SMART`) and interactive `R` full parallel SMART rescan banners with the standard 10-frame Braille spinner (`⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏`) paired with a compact 10-cell percentage bar and live device/array target (`lsblk & /proc/mdstat` → `SMART /dev/sdd (5/12)` → `mdadm /dev/md0`) via `run_with_spinner(..., progress=True)`.
  - Switched parallel SMART probing to `as_completed` so progress updates the instant each physical drive responds.
  - Animates smoothly on a TTY (`\r\033[2K` with clean `\033[2K\r\033[?25h` teardown on startup; `\033[2;1H\033[2K` inside the interactive alt screen) and automatically disables spinner ANSI output when piped or run from cron/MOTD.

---

## [18.0.0] - 2026-12-18

### Added & Changed
- **Progressive Drill-Down TUI Architecture (`L0 → L1 → L2`)**:
  - Upgraded from flat overview/modals to full rounded box-drawing `duf`-style progressive drill-down: **L0 Overview** (RAID array cards + standalone disk card) → **L1 Focused Array / Drive Inspector** (reduces away unrelated cards, showing live scrub telemetry, sector bookmarks, and selectable SMART attributes) → **L2 Action Checkpoint / SMART Attribute Deep-Dive** (reduces away L1 menus to show only the focused summary and confirmation/explanation box).
  - Added live breadcrumb bar (`Overview ❯ /dev/mdX ❯ Action`) and responsive `render_junction_line` / `render_grid_row` / `render_full_span_row` grid primitives with East-Asian display-width safety (`char_width`).
- **`ncrush` UI/UX Standard Adoption**:
  - Added automatic light/dark terminal adaptation via live OSC 11 background luminance detection (`\033]11;?\007` on `stderr`/`/dev/tty`, with `COLORFGBG` fallback) and native default foreground (`\033[39m`) so colors stay legible on both white and dark terminals without a theme selector.
  - Embedded the signature border-toned `⬡`/`⬢` marker in the bottom-right box border (`╰───⬡─╯`) of Overview, Focused RAID/Drive, and L2 Checkpoint boxes, breathing smoothly via surgical 1-cell ANSI updates (`read_key_pulsed`) at ~16 fps in interactive mode and subtly static in `--static`/piped mode.
  - Bound `b` / `B` to step back up one level across all L1 and L2 views.

---

## [17.0.0] - 2026-11-02

### Changed
- **Rebrand to `mdamn`**:
  - Renamed `raid.py` to `mdamn.py` and unified the CLI command, TUI header, modal titles, `pyproject.toml`, and `README.md` around **`mdamn`**.
  - Removed legacy `raid` command aliases/symlinks to keep the utility single-purpose and unambiguous.
  - Provisioned `/usr/local/bin/mdamn` and `/home/hu5h/.local/bin/mdamn`.

---

## [16.1.0] - 2026-11-02

### Added
- **3-Option Command Checkpoint (`[y] Yes, Execute` / `[n] No, Cancel` / `[i] Info & Impact`)**:
  - Removed right-side `(i)` clutter from individual action menu rows and replaced it with a general header prompt (`Select Action (↑/↓: Move · Enter: Checkpoint [Yes / No / (i) Info & Impact]):`).
  - Selecting **any** hardware/kernel command (`[p] Pause`, `[r] Resume`, `[f] Full Check`, `[x] Stop & Reset`, `[m] Parity Repair`, `[1] Quiet 50 MB/s`, `[2] System Default 200 MB/s`, `[3] Turbo 1,000 MB/s`) now opens a mandatory **Command Checkpoint** before touching sysfs or physical drives.
  - Inside the checkpoint, you always have 3 choices (navigable via `←` / `→` + `Enter` or direct hotkeys `y`, `n`, `i`):
    1. **`[y] Yes, Execute`** — Confirm and apply the command.
    2. **`[n] No, Cancel`** — Abort safely and return to the action menu.
    3. **`[i] Info & Impact`** — Expand/hide the detailed **(i) Information & Hardware Impact** drawer (Safety classification, exact `/sys/block/mdX/md/` target, driver behavior, and physical drive thermal/head/I/O impact) right inside the checkpoint before deciding `Yes` or `No`.
  - Default cursor focus inside the checkpoint starts on **`[i] Info & Impact`** so accidentally double-pressing `Enter` never executes a hardware action.

---

## [16.0.1] - 2026-11-02

### Improved & Fixed
- **Tight Dynamic Column Layout (`compute_layout`)**:
  - Replaced loose hardcoded column widths (`<24`, `<10`, `<18` for `Errors`, etc.) with exact dynamic column widths computed across all RAID member drives and standalone drives with a strict 2-space column gutter.
- **Unified X-Coordinate Alignment for Selection Hints**:
  - Padded `State` consistently across RAID member disks (`active sync`) and standalone disks (`-`) and unified `row_w` across RAID headers, RAID disks, and standalone disks so `[Enter: Actions]`, `[Enter: Details]`, and `[Enter: Collapse]` (as well as the full-row selection highlight `BG_SEL`) align on the exact same X column.
  - Moved active/paused scrub progress onto a dedicated indented sub-line (`╰─ Scrub: ...`) so the RAID header line maintains fixed column alignment regardless of scrub state.
- **Closed Square-ish Rounded Box Borders (`make_box`)**:
  - Added `make_box` using ANSI-stripped visual width calculation (`vis_len`) to render closed rounded boxes (`╭─── ... ───╮`, `│ ... │`, `├────┤`, `╰────╯`) whose right-hand border closes cleanly and aligns flush with the table right edge (`row_w`).
  - Replaced variable-width emojis in the RAID Control Modal with fixed 1-cell `[p]`, `[r]`, `[f]`, `[x]`, `[m]`, `[1]`, `[2]`, `[3]`, `[d]`, `[q]` labels and added direct keyboard hotkey support inside the modal.
  - Added recursive `lsblk` child mount resolution so nested LVM volumes on standalone disks (e.g., `sda3 -> /`) display their mountpoint in the expanded drive drawer.

---

## [16.0.0] - 2026-11-02

### Added
- **Interactive Arrow-Key Terminal UI (TUI)**:
  - Navigate seamlessly up and down (`↑` / `↓` or `k` / `j`) across all MDADM RAID arrays and physical drives (RAID members and standalone disks) using an alternate screen buffer with zero external dependencies.
  - Live background refresh of RAID scrub/sync progress, speed, and sector counters every 2 seconds without interrupting keyboard navigation or re-polling slow `smartctl` queries.
- **Interactive RAID Action & Control Modal (`Enter` on any RAID array)**:
  - **Pause Check / Scrub**: Reads current `sync_completed` sector offset, sets `/sys/block/mdX/md/sync_action` to `idle`, and saves the exact sector position into `/sys/block/mdX/md/sync_min`.
  - **Resume Check / Scrub**: Resumes parity check from the saved `sync_min` sector offset.
  - **Start Full Check from 0%**: Resets `sync_min` to `0`, `sync_max` to `max`, and starts a full parity scrub from the beginning (with `[y/N]` confirmation prompt if a check is already underway or paused).
  - **Stop & Reset Check**: Sets `sync_action` to `idle` and clears `sync_min` back to `0`.
  - **Parity Repair Scrub**: Triggers `repair` mode via `sync_action`.
  - **Scrub Speed Profiles**: One-click speed presets (`Quiet: 50 MB/s max`, `System Default: 200 MB/s max`, `Turbo: 1,000 MB/s max`) modifying `sync_speed_min` and `sync_speed_max`.
  - **Raw Detail Toggle**: View complete `mdadm --detail` output inline inside the modal.
- **Expandable Drive SMART & Hardware Inspector (`Enter` on any Drive, or `a` for all)**:
  - Expands an inline detail drawer showing full untruncated Model and Serial Number, Firmware Version, SMART overall health status, Rotation Rate, Form Factor, SATA/Interface link speed, exact Power-On Hours (with years/days calculation), Power Cycle Count, Load Cycle Count, MD array slot/kernel state/error counter (or `lsblk` partitions/mounts for standalone drives), critical SMART attribute table, and latest SMART self-test result.
- **Static Mode (`-s` / `--static`) & Non-TTY Auto-Detection**:
  - Added `-s` / `--static` flag for scripts, cron jobs, and MOTD generators (`/etc/update-motd.d/95-raid`).
  - Automatically falls back to static output when `stdin` or `stdout` is not a TTY (e.g., `raid > /home/hu5h/raid.out`).
- **Direct CLI Action Flags**:
  - Added `--pause [md]`, `--resume [md]`, `--check-full [md]`, and `--stop-check [md]` for non-interactive CLI control.

### Fixed
- **Scrub Progress Display on Healthy Arrays**: Fixed an issue where active `CHECKING` scrub progress, speed, and ETA were omitted from single-line healthy array headers in static output.
- **Paused Check Visibility**: Arrays with a paused scrub (`sync_action == 'idle'` and `sync_min > 0`) now display `■ PAUSED` along with the saved scrub percentage and progress bar in both static and interactive modes.

---

## [15.0.1] - 2026-10-23

### Added
- **Privilege Auto-Elevation**: Automatically elevates with `sudo` when run by an unprivileged user, resolving the executable's absolute path and preserving CLI arguments.
- **Secure-Path Provisioning**: Automatically provisions `/usr/local/bin/raid -> /mnt/shin6/git/raid/raid.py` upon root elevation so `sudo raid` is immediately available in restricted `secure_path` environments.

---

## [15.0.0] - 2026-10-23

### Added
- **Git Repository Migration**: Formalized repository structure under version control.
- **CLI Flags**: Added `-v` / `--version` and `-h` / `--help` flags for non-root query capabilities.
- **Documentation**: Added comprehensive `README.md` and `pyproject.toml` configuration.
- **Array Telemetry**: MDADM software RAID state tracking (`CLEAN`, `ACTIVE`, `DEGRADED`, `REBUILDING`, `CHECKING`), RAID level, device count (`active/total`), mismatch counts (`mismatch_cnt`), mount point usage bars, and live rebuild/resync/scrub progress with ETA estimation.
- **Drive SMART Diagnostics**: Automated SMART query via `smartctl` for drive Model, Serial, Size, Media Type (`SSD` / `HDD` via rotational queue), Power-On Hours (`POH`), Temperature (`°C`), Sector error tracking (`Current_Pending_Sector`, `Offline_Uncorrectable`, `Reallocated_Sector_Ct`), and array membership state (`active sync`, `spare`, `faulty`).
- **Standalone Disk Telemetry**: Enumeration and health monitoring for non-RAID disks and OS drives.
