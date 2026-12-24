#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""mdamn — Single-file, zero-dependency Linux MDADM & SMART TUI/CLI monitor.

Inspects Linux software RAID arrays (/proc/mdstat, /sys/block/mdX/md/, mdadm)
and physical block devices (lsblk, smartctl) using only the Python 3 standard
library. Provides an interactive progressive drill-down TUI (Level 0 Overview
-> Level 1 Focused Array/Drive -> Level 2 Action Checkpoint / SMART Deep-Dive)
following the ncrush terminal UI/UX standard, plus a static non-interactive
report mode for cron, MOTD, and piped output.

Security & Trust Boundaries:
  - Privileges: Requires root (euid == 0) to read SMART data via smartctl,
    query mdadm --detail, and write /sys/block/mdX/md/ control knobs. When
    started without root, explicitly re-execs via sudo (os.execvp); exits 1
    if sudo is missing or fails. On root startup, ensures /usr/local/bin/mdamn
    symlinks to this script and removes any legacy /usr/local/bin/raid symlink.
  - Subprocess safety: Executes fixed system utilities (df -hPT, lsblk -J,
    mdadm --detail <md>, smartctl --all <dev>, smartctl -t <type> <dev>,
    smartctl -X <dev>) via subprocess.run(..., shell=True) with captured
    output; SMART self-test triggers enforce a 10-second timeout.
  - File system writes: Strictly read-only during passive monitoring, static
    reports, and 2-second sysfs refresh loops. Writes occur only for:
      1. Root startup symlink maintenance at /usr/local/bin/mdamn (and removal
         of legacy /usr/local/bin/raid).
      2. Kernel MD sysfs writes under /sys/block/mdX/md/ (sync_action,
         sync_min, sync_max, sync_speed_min, sync_speed_max) triggered either
         by explicit CLI action flags or after interactive L2 Checkpoint
         confirmation.
  - Network egress & privacy: Strictly local; makes zero network connections
    and sends no telemetry off-host.
  - Secret handling: Reads only local block-device metadata, /proc/mdstat, and
    sysfs counters; never accesses, logs, or exports credentials or user files.

Exit Codes:
  - 0: Normal completion (--version, --help, static report, interactive quit,
       SIGINT/SIGTERM clean terminal restore, or CLI RAID action completion).
  - 1: Fatal startup/precondition failure (missing root/sudo, missing required
       binary mdadm/smartctl/lsblk, or no MDADM arrays found for a CLI action).
"""

################################################################################
# mdamn — Linux MDADM & SMART TUI/CLI (ncrush UIUX)
# Version: 18.3.0
################################################################################

VERSION = "18.3.0"

import os
import re
import sys
import json
import math
import time
import tty
import termios
import select
import shutil
import signal
import textwrap
import threading
import subprocess
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from pathlib import Path

################################################################################
# Colors & Styling (ncrush adaptive dark/light palette — zero theme selector)
################################################################################

THEME_DARK = {
    'RED':       '\033[38;5;203m',
    'GREEN':     '\033[38;5;150m',
    'YELLOW':    '\033[38;5;221m',
    'BLUE':      '\033[38;5;111m',
    'CYAN':      '\033[38;5;117m',
    'MAGENTA':   '\033[38;5;183m',
    'GRAY':      '\033[38;5;245m',
    'DARK_GRAY': '\033[38;5;238m',
    'WHITE':     '\033[39m',
    'BG_SEL':    '\033[48;5;236m',
    'SIG_LO':    28,
    'SIG_HI':    78,
}
THEME_LIGHT = {
    'RED':       '\033[38;5;160m',
    'GREEN':     '\033[38;5;28m',
    'YELLOW':    '\033[38;5;136m',
    'BLUE':      '\033[38;5;25m',
    'CYAN':      '\033[38;5;31m',
    'MAGENTA':   '\033[38;5;127m',
    'GRAY':      '\033[38;5;242m',
    'DARK_GRAY': '\033[38;5;250m',
    'WHITE':     '\033[39m',
    'BG_SEL':    '\033[48;5;254m',
    'SIG_LO':    232,
    'SIG_HI':    168,
}

RED = GREEN = YELLOW = BLUE = CYAN = MAGENTA = GRAY = DARK_GRAY = WHITE = BG_SEL = ''
SIG_LO, SIG_HI = 28, 78
BOLD      = '\033[1m'
DIM       = '\033[2m'
RESET     = '\033[0m'

ANSI_RE   = re.compile(r'\x1b\[[0-9;]*[a-zA-Z]')
SPINNER_FRAMES = ('⠋', '⠙', '⠹', '⠸', '⠼', '⠴', '⠦', '⠧', '⠇', '⠏')


def supports_truecolor():
    """
    Input:
      - Parameters: None.
      - External Sources:
          * Environment variables: TERM_PROGRAM, TERM, COLORTERM.

    Objective:
      Determine whether the active terminal supports 24-bit RGB SGR escape
      sequences (38;2;r;g;b) for the breathing ncrush signature glyph, so
      256-color terminals such as macOS Terminal.app fall back cleanly.
      Processing rules:
        1. Return False immediately for Apple_Terminal, empty TERM, or 'dumb'.
        2. Return True if COLORTERM (lowercased) is 'truecolor' or '24bit'.
        3. Otherwise return True only for known truecolor TERM_PROGRAM values.

    Output:
      - Return (bool): True if 24-bit SGR is supported; False for 256-color
        fallback.
      - Side Effects: None (read-only environment inspection).

    Example Output:
      True   # COLORTERM='truecolor' or TERM_PROGRAM='iTerm.app'
      False  # TERM_PROGRAM='Apple_Terminal' or TERM='dumb'
    """
    if os.environ.get('TERM_PROGRAM') == 'Apple_Terminal' or os.environ.get('TERM', '') in ('', 'dumb'):
        return False
    ct = os.environ.get('COLORTERM', '').lower()
    if ct in ('truecolor', '24bit'):
        return True
    return os.environ.get('TERM_PROGRAM', '') in (
        'iTerm.app', 'WezTerm', 'vscode', 'ghostty', 'Alacritty', 'kitty', 'Hyper',
    )


def _parse_osc11_lum(resp):
    """
    Input:
      - Parameters:
          * resp (str): Raw ASCII response buffer read from the terminal after
            sending an OSC 11 background color query.
      - External Sources: None.

    Objective:
      Extract the terminal background RGB triplet (rgb:RRRR/GGGG/BBBB or
      shorter hex channel widths) from an OSC 11 reply and compute relative
      Rec. 709 luminance in [0.0, 1.0]. Returns None if no valid rgb: token
      appears in resp.

    Output:
      - Return (float | None): Relative luminance in [0.0, 1.0], or None when
        resp does not contain a parseable OSC 11 rgb: payload.
      - Side Effects: None (pure function).

    Example Output:
      0.0715  # dark terminal background (e.g. 'rgb:1212/1212/1212')
      0.9608  # light terminal background (e.g. 'rgb:f5f5/f5f5/f5f5')
      None    # empty or non-matching terminal reply
    """
    m = re.search(r'rgb:([0-9a-fA-F]+)/([0-9a-fA-F]+)/([0-9a-fA-F]+)', resp)
    if not m:
        return None
    r, g, b = (int(ch, 16) / max(1, (16 ** len(ch)) - 1) for ch in m.groups())
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def detect_terminal_theme(timeout=0.12):
    """
    Input:
      - Parameters:
          * timeout (float): Maximum seconds to wait for an OSC 11 terminal
            background reply (default 0.12; capped to 0.04 inside tmux).
      - External Sources:
          * Environment variables: NCRUSH_THEME, TERM, STY, TMUX, COLORFGBG.
          * Terminal streams / device: sys.stdin, sys.stderr, or /dev/tty
            (temporary non-canonical raw read via termios + select).

    Objective:
      Auto-detect whether the terminal has a 'light' or 'dark' background so
      the adaptive ncrush palette remains legible without a theme selector.
      Processing rules:
        1. Honor explicit NCRUSH_THEME='dark'|'light' override immediately.
        2. Skip OSC 11 when TERM is empty/dumb or inside bare GNU screen (STY
           without TMUX) to prevent stalls; cap timeout to 40ms under tmux.
        3. Send OSC 11 query ('\\033]11;?\\007') with echo disabled, read until
           BEL/ST terminator or deadline, and classify luminance >= 0.5 as
           'light' else 'dark'. Fail-open on any TTY error while always
           restoring termios settings and closing /dev/tty if opened.
        4. Fall back to COLORFGBG background color index (7, 15, or 244..255
           -> 'light'), defaulting to 'dark'.

    Output:
      - Return (str): Either 'light' or 'dark'.
      - Side Effects: Temporarily toggles termios ECHO/ICANON and writes an
        OSC 11 query sequence to stderr or /dev/tty when probing live TTYs;
        restores original termios attributes in a finally block.

    Example Output:
      'dark'
      'light'
    """
    # Step 1: Honor explicit environment override before probing any TTY.
    forced = os.environ.get('NCRUSH_THEME', '').strip().lower()
    if forced in ('dark', 'light'):
        return forced

    # Step 2: Determine multiplexer context and effective OSC 11 wait cap.
    term = os.environ.get('TERM', '')
    in_screen = bool(os.environ.get('STY')) or term.startswith('screen')
    in_tmux = bool(os.environ.get('TMUX'))
    eff_timeout = min(timeout, 0.04) if in_tmux else timeout

    # Step 3: Probe terminal background luminance via OSC 11 when safe.
    if term not in ('', 'dumb') and not (in_screen and not in_tmux):
        in_fd = out_fd = None
        close_fd = False
        try:
            if sys.stdin.isatty() and sys.stderr.isatty():
                in_fd, out_fd = sys.stdin.fileno(), sys.stderr.fileno()
            else:
                in_fd = out_fd = os.open('/dev/tty', os.O_RDWR | os.O_NOCTTY)
                close_fd = True
        except OSError:
            in_fd = None

        if in_fd is not None:
            old = None
            try:
                old = termios.tcgetattr(in_fd)
                new = termios.tcgetattr(in_fd)
                new[3] &= ~(termios.ECHO | termios.ICANON)
                new[6][termios.VMIN] = 0
                new[6][termios.VTIME] = 0
                termios.tcsetattr(in_fd, termios.TCSANOW, new)
                os.write(out_fd, b'\033]11;?\007')
                buf = bytearray()
                deadline = time.monotonic() + eff_timeout
                while time.monotonic() < deadline:
                    rem = deadline - time.monotonic()
                    if not select.select([in_fd], [], [], min(0.02, max(0.001, rem)))[0]:
                        if buf and (b'\007' in buf or b'\033\\' in buf):
                            break
                        continue
                    chunk = os.read(in_fd, 256)
                    if not chunk:
                        break
                    buf.extend(chunk)
                    if b'\007' in buf or b'\033\\' in buf:
                        break
                lum = _parse_osc11_lum(buf.decode('ascii', errors='ignore'))
                if lum is not None:
                    return 'light' if lum >= 0.5 else 'dark'
            except Exception:
                # Fail-open: TTY/termios/select errors during optional OSC 11
                # probing must never abort startup; fall through to COLORFGBG.
                pass
            finally:
                if old is not None:
                    try:
                        termios.tcsetattr(in_fd, termios.TCSANOW, old)
                    except Exception:
                        # Fail-open: best-effort termios restore on teardown
                        # (fd may have closed or detached during probe).
                        pass
                if close_fd:
                    try:
                        os.close(in_fd)
                    except OSError:
                        pass

    # Step 4: Fall back to COLORFGBG background index, defaulting to 'dark'.
    fgbg = os.environ.get('COLORFGBG', '')
    if ';' in fgbg:
        try:
            bg = int(fgbg.rsplit(';', 1)[-1])
            if bg in (7, 15) or (244 <= bg <= 255):
                return 'light'
        except ValueError:
            pass
    return 'dark'


def apply_ncrush_theme(mode=None):
    """
    Input:
      - Parameters:
          * mode (str | None): Explicit theme name ('dark' or 'light'), or
            None to auto-detect via detect_terminal_theme().
      - External Sources:
          * Module constants THEME_DARK, THEME_LIGHT.
          * Indirectly reads TTY/environment via detect_terminal_theme() when
            mode is None or unrecognized.

    Objective:
      Bind the module-level ANSI color globals (RED, GREEN, YELLOW, BLUE,
      CYAN, MAGENTA, GRAY, DARK_GRAY, WHITE, BG_SEL) and breathing pulse
      luminance bounds (SIG_LO, SIG_HI) to the selected light or dark palette.

    Output:
      - Return (str): Active theme mode applied ('dark' or 'light').
      - Side Effects: Mutates module-level palette globals RED, GREEN, YELLOW,
        BLUE, CYAN, MAGENTA, GRAY, DARK_GRAY, WHITE, BG_SEL, SIG_LO, SIG_HI.

    Example Output:
      'dark'
      'light'
    """
    global RED, GREEN, YELLOW, BLUE, CYAN, MAGENTA, GRAY, DARK_GRAY, WHITE, BG_SEL, SIG_LO, SIG_HI
    chosen = mode if mode in ('dark', 'light') else detect_terminal_theme()
    pal = THEME_LIGHT if chosen == 'light' else THEME_DARK
    RED, GREEN, YELLOW = pal['RED'], pal['GREEN'], pal['YELLOW']
    BLUE, CYAN, MAGENTA = pal['BLUE'], pal['CYAN'], pal['MAGENTA']
    GRAY, DARK_GRAY, WHITE, BG_SEL = pal['GRAY'], pal['DARK_GRAY'], pal['WHITE'], pal['BG_SEL']
    SIG_LO, SIG_HI = pal['SIG_LO'], pal['SIG_HI']
    return chosen


apply_ncrush_theme('dark')


def strip_ansi(s):
    """
    Input:
      - Parameters:
          * s (str): Input text potentially containing ANSI CSI SGR escapes.
      - External Sources:
          * Module regex ANSI_RE.

    Objective:
      Remove all ANSI CSI escape sequences from s so callers can measure or
      compare plain visible characters.

    Output:
      - Return (str): Plain string with all ANSI CSI escape sequences stripped.
      - Side Effects: None (pure function).

    Example Output:
      '/dev/md0 ACTIVE'  # from '\\033[38;5;150m/dev/md0 ACTIVE\\033[0m'
    """
    return ANSI_RE.sub('', s)


def char_width(ch):
    """
    Input:
      - Parameters:
          * ch (str): Single Unicode character.
      - External Sources:
          * Python stdlib unicodedata character property tables.

    Objective:
      Compute the terminal cell display width of a single Unicode character
      so box borders and table columns remain aligned when model names or
      status badges include combining marks or wide East-Asian glyphs.
      Processing rules:
        1. Combining characters return width 0.
        2. East-Asian Wide ('W') or Fullwidth ('F') characters return width 2.
        3. All other characters return width 1.

    Output:
      - Return (int): Terminal cell width (0, 1, or 2).
      - Side Effects: None (pure function).

    Example Output:
      1  # char_width('A') or char_width('⬡')
      2  # char_width('漢')
      0  # char_width('\\u0301')
    """
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ('W', 'F') else 1


def vis_len(s):
    """
    Input:
      - Parameters:
          * s (str): Text string optionally containing ANSI CSI escape codes.
      - External Sources:
          * Module regex ANSI_RE and unicodedata tables via char_width().

    Objective:
      Calculate the exact rendered terminal column width of s by stripping
      ANSI escape codes and summing char_width() across all remaining glyphs.

    Output:
      - Return (int): Non-negative display column count.
      - Side Effects: None (pure function).

    Example Output:
      12  # vis_len('\\033[1m/dev/md0 OK!\\033[0m')
    """
    return sum(char_width(c) for c in ANSI_RE.sub('', s))


def truncate_ansi(text, max_w):
    """
    Input:
      - Parameters:
          * text (str): ANSI-styled text string to fit into max_w columns.
          * max_w (int): Maximum allowed terminal display width in columns.
      - External Sources:
          * Module constants ANSI_RE, GRAY, RESET.

    Objective:
      Truncate ANSI-styled text cleanly to max_w visible display cells while
      preserving active SGR escape sequences, respecting wide/combining glyph
      widths, and appending a gray '..' ellipsis when max_w >= 4.
      Processing rules:
        1. Return '' if max_w <= 0; return text unchanged if vis_len(text) <= max_w.
        2. Reserve 2 cells for '..' when max_w >= 4.
        3. Copy text segment-by-segment around ANSI matches, stopping before
           any character whose width would exceed limit, then append '..' + RESET
           (or RESET alone when max_w < 4).

    Output:
      - Return (str): Original string if it fits, or ANSI-safe truncated string
        guaranteed not to exceed max_w visible cells.
      - Side Effects: None (pure function).

    Example Output:
      '\\033[38;5;117mSMART /dev/s..\\033[0m'  # truncated to max_w=14
    """
    if max_w <= 0:
        return ''
    if vis_len(text) <= max_w:
        return text
    limit = max(0, max_w - 2) if max_w >= 4 else max_w
    out, vis, pos, done = [], 0, 0, False
    for m in ANSI_RE.finditer(text):
        for ch in text[pos:m.start()]:
            cw = char_width(ch)
            if vis + cw > limit:
                done = True
                break
            out.append(ch)
            vis += cw
        if done:
            break
        out.append(m.group(0))
        pos = m.end()
    if not done:
        for ch in text[pos:]:
            cw = char_width(ch)
            if vis + cw > limit:
                break
            out.append(ch)
            vis += cw
    return ''.join(out) + (f'{GRAY}..{RESET}' if max_w >= 4 else RESET)


def ncrush_braille(t=None, animated=True, truecolor=None):
    """
    Input:
      - Parameters:
          * t (float | None): Optional monotonic timestamp override in seconds.
          * animated (bool): True for border-toned 8 fps Braille heartbeat
            ('⠋'..'⠏') in interactive mode; False for dim static '⠋'.
          * truecolor (bool | None): Force 24-bit RGB or 256-color fallback
            (auto-detected via supports_truecolor() when None).
      - External Sources:
          * Monotonic clock time.monotonic() and module globals DARK_GRAY,
            SPINNER_FRAMES, SIG_LO, SIG_HI, RESET.

    Objective:
      Render the root ncrush bottom-left Braille border heartbeat ('╰─⠋─...')
      constrained within border luminance (SIG_LO..SIG_HI) using 24-bit RGB
      or automatic 256-color grayscale fallback on Terminal.app.

    Output:
      - Return (str): Single visible-cell ANSI-styled Braille glyph.
      - Side Effects: None (pure function).

    Example Output:
      '\\033[38;5;238m⠋\\033[0m'
    """
    if not animated:
        return f'{DARK_GRAY}{SPINNER_FRAMES[0]}{RESET}'
    now = time.monotonic() if t is None else t
    glyph = SPINNER_FRAMES[int(now * 8.0) % len(SPINNER_FRAMES)]
    s = math.sin(-now * 3.0)
    v = max(0, min(255, int(SIG_LO + (SIG_HI - SIG_LO) / (1.0 + math.exp(-5.0 * s)))))
    use_tc = supports_truecolor() if truecolor is None else truecolor
    if use_tc:
        return f'\033[38;2;{v};{v};{v}m{glyph}{RESET}'
    idx = 232 + max(0, min(23, int(round((v - 8) / 10.0))))
    return f'\033[38;5;{idx}m{glyph}{RESET}'


def ncrush_sig(t=None, animated=True, truecolor=None):
    """
    Input:
      - Parameters:
          * t (float | None): Phase angle in radians for the breathing wave
            (None derives phase from -time.monotonic() * 3.0).
          * animated (bool): When False, returns a static border-toned '⬡'
            glyph (default True).
          * truecolor (bool | None): Explicit 24-bit color toggle; None calls
            supports_truecolor().
      - External Sources:
          * Module globals DARK_GRAY, RESET, SIG_LO, SIG_HI.
          * Monotonic clock via time.monotonic() when t is None.
          * Terminal capability env vars via supports_truecolor() when
            truecolor is None.

    Objective:
      Render the 1-cell ncrush bottom-right box signature glyph ('⬡' / '⬢')
      modulated by a smooth sigmoid-shaped sine wave between SIG_LO and SIG_HI
      using either 24-bit truecolor grayscale or 256-color grayscale fallback
      (indices 232..255).

    Output:
      - Return (str): Single visible glyph wrapped in ANSI color and RESET.
      - Side Effects: None (read-only clock and env access).

    Example Output:
      '\\033[38;5;238m⬡\\033[0m'            # animated=False (dark static)
      '\\033[38;2;75;75;75m⬢\\033[0m'       # animated=True, truecolor=True
      '\\033[38;5;239m⬢\\033[0m'            # animated=True, truecolor=False
    """
    if not animated:
        return f'{DARK_GRAY}⬡{RESET}'
    if t is None:
        t = -time.monotonic() * 3.0
    s = math.sin(t)
    v = max(0, min(255, int(SIG_LO + (SIG_HI - SIG_LO) / (1.0 + math.exp(-5.0 * s)))))
    glyph = '⬢' if s > 0 else '⬡'
    use_tc = supports_truecolor() if truecolor is None else truecolor
    if use_tc:
        return f'\033[38;2;{v};{v};{v}m{glyph}{RESET}'
    idx = 232 + max(0, min(23, int(round((v - 8) / 10.0))))
    return f'\033[38;5;{idx}m{glyph}{RESET}'


def find_ncrush_marker(visible_lines):
    """
    Input:
      - Parameters:
          * visible_lines (list[str]): Rendered screen lines currently visible
            in the interactive viewport (top-to-bottom).
      - External Sources:
          * Module regex ANSI_RE.

    Objective:
      Locate the 1-based terminal cursor coordinate (row, col) of the trailing
      ncrush box border signature ('─⬡─╯', '─⬢─╯', '-⬡-+', or '-⬢-+') so
      read_key_pulsed() animates only that single border cell without
      redrawing the frame or colliding with body/footer glyphs.

    Output:
      - Return (tuple[int, int] | None): 1-based (row, col) coordinates of the
        bottom-most border signature glyph, or None if scrolled off-screen.
      - Side Effects: None (pure function).

    Example Output:
      (28, 94)  # marker located on row 28, column 94
      None      # marker scrolled off-screen
    """
    for r_idx in range(len(visible_lines) - 1, -1, -1):
        plain = ANSI_RE.sub('', visible_lines[r_idx]).rstrip()
        for suffix in ('─⬡─╯', '─⬢─╯', '-⬡-+', '-⬢-+'):
            if plain.endswith(suffix):
                pos = len(plain) - 3
                return (r_idx + 1, sum(char_width(c) for c in plain[:pos]) + 1)
    return None


def find_ncrush_braille(visible_lines):
    """
    Input:
      - Parameters:
          * visible_lines (list[str]): Rendered screen lines currently visible
            in the interactive viewport (top-to-bottom).
      - External Sources:
          * Module constants ANSI_RE and SPINNER_FRAMES.

    Objective:
      Locate the 1-based terminal cursor coordinate (row, col) of the
      bottom-left root Braille border glyph ('╰─⠋─...' or '+-⠋-...') so
      read_key_pulsed() animates only that border cell without colliding with
      body/footer text.

    Output:
      - Return (tuple[int, int] | None): 1-based (row, col) coordinates of the
        bottom-left border Braille glyph, or None if scrolled off-screen.
      - Side Effects: None (pure function).

    Example Output:
      (28, 5)
      None
    """
    for r_idx in range(len(visible_lines) - 1, -1, -1):
        plain = ANSI_RE.sub('', visible_lines[r_idx])
        stripped = plain.lstrip(' ')
        lead = len(plain) - len(stripped)
        if len(stripped) >= 4 and stripped[2] in SPINNER_FRAMES:
            if (stripped.startswith('╰─') and stripped[3] == '─') or (stripped.startswith('+-') and stripped[3] == '-'):
                pos = lead + 2
                return (r_idx + 1, sum(char_width(c) for c in plain[:pos]) + 1)
    return None


def recenter_scroll(sel_line, total_lines, avail_h, cycle_step=0):
    """
    Input:
      - Parameters:
          * sel_line (int): 0-based line index of the highlighted row inside
            the rendered screen buffer.
          * total_lines (int): Total rendered line count.
          * avail_h (int): Visible terminal viewport height in rows.
          * cycle_step (int): Consecutive Ctrl+L tap counter (0=center,
            1=top, 2=bottom, modulo 3).
      - External Sources: None.

    Objective:
      Compute the Emacs-style Ctrl+L recenter-top-bottom scroll offset for
      sel_line, cycling center -> top -> bottom on repeated Ctrl+L presses
      and clamping strictly within [0, max(0, total_lines - avail_h)].

    Output:
      - Return (int): Clamped 0-based scroll_offset row index.
      - Side Effects: None (pure function).

    Example Output:
      8
    """
    max_top = max(0, total_lines - avail_h)
    mode = cycle_step % 3
    if mode == 0:
        target = sel_line - (avail_h // 2)
    elif mode == 1:
        target = sel_line - 2
    else:
        target = sel_line - avail_h + 4
    return max(0, min(max_top, target))


def render_keymap_help_view(layout, indent='  '):
    """
    Input:
      - Parameters:
          * layout (dict): Table geometry from compute_layout().
          * indent (str): Leading indentation spaces (default '  ').
      - External Sources:
          * Module theme globals CYAN, YELLOW, WHITE, GRAY, DARK_GRAY, BOLD,
            RESET.

    Objective:
      Render the ncrush v1.4.0 boxed Keybindings Reference overlay ('?')
      summarizing Unix/Emacs/less/Vim navigation controls and mdamn L0/L1/L2
      RAID & SMART hotkeys.

    Output:
      - Return (tuple[list[str], int]): (boxed_lines, sel_line_idx).
      - Side Effects: None (pure rendering function).

    Example Output:
      (['  ╭──────...──────╮', '  │ KEYBOARD SHORTCUTS ... │', ..., '  ╰──...⬡─╯'], 0)
    """
    inner_w = layout['inner_w']
    rows = [
        ('↑ / ↓ · k / j · Ctrl+P / Ctrl+N', 'Move selection cursor one row'),
        ('v / Ctrl+V / Ctrl+F / PgDn',      'Page down (full visible viewport)'),
        ('V / Alt+V / Ctrl+B / PgUp',       'Page up (full visible viewport)'),
        ('d / Ctrl+D · u / Ctrl+U',         'Half-page down / half-page up (L0)'),
        ('g / Home / < · G / End / >',      'Jump to top / jump to bottom'),
        ('Ctrl+L',                          'Recenter (center → top → bottom) + clean redraw'),
        ('Enter / Space / →',               'Drill down (L0→L1→L2)'),
        ('b / Esc / Backspace / ←',         'Step back one level'),
        ('r · R',                           'Fast MDADM refresh · Full parallel SMART rescan'),
        ('? · q / Ctrl+C',                  'Toggle this help overlay · Quit cleanly'),
    ]
    lines = [
        render_junction_line([], [inner_w - 2], '╭', '╮', '─', DARK_GRAY, indent),
        render_full_span_row(f'{CYAN}{BOLD}KEYBOARD SHORTCUTS{RESET}  {GRAY}— ncrush v1.4.0 Unix / Emacs / less / Vim Keymap{RESET}', inner_w, DARK_GRAY, indent),
        render_junction_line([inner_w - 2], [inner_w - 2], '├', '┤', '─', DARK_GRAY, indent),
    ]
    for keys_s, desc_s in rows:
        lines.append(render_full_span_row(f'  {YELLOW}{keys_s:<33}{RESET}  {WHITE}{desc_s}{RESET}', inner_w, DARK_GRAY, indent))
    lines.append(render_junction_line([inner_w - 2], [inner_w - 2], '├', '┤', '─', DARK_GRAY, indent))
    lines.append(render_full_span_row(f'{GRAY}Press ?, Esc, Enter, Space, or q to close help.{RESET}', inner_w, DARK_GRAY, indent))
    lines.append(render_junction_line([inner_w - 2], [], '╰', '╯', '─', DARK_GRAY, indent, sig=True, sig_animated=True))
    return lines, 0


def run_with_spinner(label, fn, *args, color=None, clear_screen=False, enabled=True, progress=False, **kwargs):
    """
    Input:
      - Parameters:
          * label (str): Primary status text displayed next to the spinner.
          * fn (callable): Blocking callable to run in a background thread.
          * *args: Positional arguments forwarded to fn.
          * color (str | None): ANSI color for spinner and progress bar
            (defaults to module global CYAN).
          * clear_screen (bool): When True, clears the screen and draws on
            row 2 (used inside the interactive alternate screen); when False,
            hides the cursor and animates on the current line (default False).
          * enabled (bool): Set False to bypass spinner rendering (default True).
          * progress (bool): When True, injects an on_progress callback kwarg
            into fn so it can report pct/done/total/detail updates (default False).
          * **kwargs: Keyword arguments forwarded to fn.
      - External Sources:
          * Terminal stream sys.stdout (isatty() check and ANSI writes).
          * Terminal dimensions via shutil.get_terminal_size().
          * Module constants SPINNER_FRAMES, CYAN, BOLD, DARK_GRAY, WHITE,
            GRAY, RESET.

    Objective:
      Execute a blocking hardware-probing callable on a daemon worker thread
      while animating a 10-frame Braille spinner, optional 10-cell progress bar,
      percentage readout, and active device detail on TTYs.
      Processing rules:
        1. If disabled or stdout is not a TTY, run fn(*args, **kwargs) directly
           with zero ANSI spinner output (safe for cron/MOTD/pipes).
        2. Spawn a daemon thread capturing return value or any BaseException
           (fail-closed: re-raises the exact worker exception in the caller).
        3. Poll completion at ~12.5 fps (0.08s), adapting bar layout for narrow
           terminals (< 72 columns) and truncating to terminal width.
        4. Always clear the inline spinner line and restore cursor visibility
           in finally when clear_screen is False.

    Output:
      - Return (Any): Exact return value produced by fn(*args, **kwargs).
      - Side Effects: Spawns a daemon thread; writes ANSI spinner frames,
        cursor hide/show sequences, and line erases to sys.stdout on TTYs.

    Example Output:
      {'raids': [...], 'standalone': [...], 'df_out': '...', 'updated_at': '2026-12-19 02:15:00'}
    """
    # Step 1: Bypass spinner animation cleanly when disabled or not on a TTY.
    if not enabled or not sys.stdout.isatty():
        return fn(*args, **kwargs)

    if color is None:
        color = CYAN

    # Step 2: Prepare thread-safe progress state and daemon worker thread.
    state = {'pct': None, 'detail': ''}
    state_lock = threading.Lock()
    result, err = [None], [None]
    finished = threading.Event()

    def _report(pct=None, detail=None, done=None, total=None):
        """Input: pct/detail/done/total -> Objective: Update shared spinner progress state thread-safely -> Output: None."""
        with state_lock:
            if done is not None and total:
                pct = int(round((done / total) * 100))
            if pct is not None:
                state['pct'] = max(0, min(100, int(pct)))
            if detail is not None:
                state['detail'] = str(detail)

    call_kwargs = dict(kwargs)
    if progress:
        call_kwargs['on_progress'] = _report

    def _worker():
        """Input: closure fn/args/call_kwargs -> Objective: Run target callable and capture result or exception -> Output: None."""
        try:
            result[0] = fn(*args, **call_kwargs)
        except BaseException as exc:
            # Fail-closed: capture every worker exception (including
            # SystemExit/KeyboardInterrupt) so the main thread restores
            # terminal cursor state in finally and re-raises it intact.
            err[0] = exc
        finally:
            finished.set()

    t = threading.Thread(target=_worker, daemon=True)
    t.start()

    # Step 3: Render live Braille spinner frames until the worker finishes.
    if clear_screen:
        sys.stdout.write('\033[H\033[J')
    else:
        sys.stdout.write('\033[?25l')

    idx = 0
    try:
        while True:
            frame = SPINNER_FRAMES[idx % len(SPINNER_FRAMES)]
            with state_lock:
                cur_pct = state['pct']
                cur_detail = state['detail']
            cols = shutil.get_terminal_size((80, 24)).columns
            bar_part = ''
            if cur_pct is not None:
                if cols >= 72:
                    filled = int(round((cur_pct / 100.0) * 10))
                    bar_part = f'  {color}{"█" * filled}{DARK_GRAY}{"░" * (10 - filled)}{RESET} {WHITE}{cur_pct:3d}%{RESET}'
                else:
                    bar_part = f'  {WHITE}{cur_pct:3d}%{RESET}'
            detail_part = f'  {GRAY}· {cur_detail}{RESET}' if cur_detail else ''
            if clear_screen:
                raw_line = f'  {color}{BOLD}{frame} {label}{RESET}{bar_part}{detail_part}'
                sys.stdout.write(f'\033[2;1H\033[2K{truncate_ansi(raw_line, max(20, cols - 1))}')
            else:
                raw_line = f'  {color}{BOLD}{frame}{RESET} {label}{bar_part}{detail_part}'
                sys.stdout.write(f'\r\033[2K{truncate_ansi(raw_line, max(20, cols - 1))}')
            sys.stdout.flush()
            if finished.wait(0.08):
                break
            idx += 1
    finally:
        # Step 4: Erase transient inline spinner and restore cursor visibility.
        if not clear_screen:
            sys.stdout.write('\033[2K\r\033[?25h')
            sys.stdout.flush()

    if err[0] is not None:
        raise err[0]
    return result[0]


def fade_line(s):
    """
    Input:
      - Parameters:
          * s (str): ANSI-styled or plain line to dim into background tone.
      - External Sources:
          * Module constants ANSI_RE, DARK_GRAY, RESET.

    Objective:
      Strip existing ANSI formatting from s and re-wrap it in DARK_GRAY so
      secondary background context recedes visually.

    Output:
      - Return (str): Dark-gray styled line ending with RESET.
      - Side Effects: None (pure function).

    Example Output:
      '\\033[38;5;238m/dev/md0\\033[0m'
    """
    return f'{DARK_GRAY}{ANSI_RE.sub("", s)}{RESET}'


def pad_cell(s, width, align='left', bg=''):
    """
    Input:
      - Parameters:
          * s (str): Cell content (may include ANSI SGR escape sequences).
          * width (int): Target visible cell width in terminal columns.
          * align (str): Horizontal alignment: 'left', 'right', or 'center'
            (default 'left').
          * bg (str): Optional ANSI background SGR prefix applied across both
            padding spaces and inner RESET transitions (default '').
      - External Sources:
          * Module constant RESET.

    Objective:
      Pad s with spaces to reach at least width visible columns (using
      vis_len() so ANSI codes and wide glyphs do not skew alignment) while
      keeping background highlight continuous across embedded RESET codes.

    Output:
      - Return (str): Padded cell string styled with bg if non-empty.
      - Side Effects: None (pure function).

    Example Output:
      '  42°C'                      # pad_cell('42°C', 6, align='right')
      '\\033[48;5;236m/dev/sda \\033[0m'  # with BG_SEL background
    """
    vlen = vis_len(s)
    pad = max(0, width - vlen)
    if bg:
        s = s.replace(RESET, RESET + bg)
    if align == 'right':
        return f'{bg}{" " * pad}{s}{RESET if bg else ""}'
    elif align == 'center':
        lp = pad // 2
        rp = pad - lp
        return f'{bg}{" " * lp}{s}{" " * rp}{RESET if bg else ""}'
    return f'{bg}{s}{" " * pad}{RESET if bg else ""}'


def render_junction_line(left_widths, right_widths, left_ch, right_ch, fill_ch='─', col=None, indent='', sig=False, sig_animated=False):
    """
    Input:
      - Parameters:
          * left_widths (list[int]): Column widths of the table section
            immediately above this border (empty list for a top cap).
          * right_widths (list[int]): Column widths of the table section
            immediately below this border (empty list for a bottom cap).
          * left_ch (str): Left border cap glyph (e.g. '╭', '├', '╰').
          * right_ch (str): Right border cap glyph (e.g. '╮', '┤', '╯').
          * fill_ch (str): Horizontal fill glyph (default '─').
          * col (str | None): ANSI border color (defaults to DARK_GRAY).
          * indent (str): Leading indentation prefix (default '').
          * sig (bool): Embed the ncrush ⬡/⬢ signature near the right edge
            when True (default False).
          * sig_animated (bool): Pass animated=True to ncrush_sig() when sig
            is enabled (default False).
      - External Sources:
          * Module constants DARK_GRAY, RESET; ncrush_sig() clock/env when
            sig=True.

    Objective:
      Build a single horizontal box-drawing rule that joins vertical column
      dividers above (left_widths) and below (right_widths) with exact Unicode
      T/cross glyphs ('┼', '┴', '┬') and optionally embeds the signature glyph
      in the penultimate horizontal cell.

    Output:
      - Return (str): Complete ANSI-colored horizontal border line.
      - Side Effects: None (pure string builder; reads clock only when
        sig=True and sig_animated=True).

    Example Output:
      '  \\033[38;5;238m╰──────────┴──────────⬡─╯\\033[0m'
    """
    # Step 1: Resolve border color and compute vertical divider offsets above/below.
    if col is None:
        col = DARK_GRAY
    top_cuts = set()
    pos = 0
    for w in left_widths[:-1]:
        pos += w + 2
        top_cuts.add(pos)
        pos += 1

    bot_cuts = set()
    pos = 0
    for w in right_widths[:-1]:
        pos += w + 2
        bot_cuts.add(pos)
        pos += 1

    # Step 2: Assemble horizontal rule with exact ┼ / ┴ / ┬ junction glyphs.
    total_inner = sum(left_widths) + 2 * len(left_widths) + max(0, len(left_widths) - 1) if left_widths else (
        sum(right_widths) + 2 * len(right_widths) + max(0, len(right_widths) - 1)
    )

    chars = []
    for i in range(total_inner):
        in_t = i in top_cuts
        in_b = i in bot_cuts
        if in_t and in_b:
            chars.append('┼')
        elif in_t:
            chars.append('┴')
        elif in_b:
            chars.append('┬')
        else:
            chars.append(fill_ch)

    # Step 3: Optionally splice the 1-cell ncrush signature into the bottom-right border.
    if sig and len(chars) >= 6 and chars[1] == fill_ch and chars[-2] == fill_ch:
        body = (
            f'{chars[0]}{RESET}{ncrush_braille(animated=sig_animated)}{col}'
            f'{"".join(chars[2:-2])}{RESET}{ncrush_sig(animated=sig_animated)}{col}{chars[-1]}'
        )
    elif sig and len(chars) >= 3 and chars[-2] == fill_ch:
        body = f'{"".join(chars[:-2])}{RESET}{ncrush_sig(animated=sig_animated)}{col}{chars[-1]}'
    else:
        body = ''.join(chars)
    return f'{indent}{col}{left_ch}{body}{right_ch}{RESET}'


def render_grid_row(cells, widths, aligns=None, col=None, indent='', selected=False, hint=''):
    """
    Input:
      - Parameters:
          * cells (list[str]): Pre-formatted cell strings for each column.
          * widths (list[int]): Target visible widths matching cells.
          * aligns (list[str] | None): Per-column alignment ('left'/'right'/
            'center'); defaults to all 'left'.
          * col (str | None): ANSI border color (defaults to DARK_GRAY).
          * indent (str): Leading indentation prefix (default '').
          * selected (bool): Highlight entire row with BG_SEL when True
            (default False).
          * hint (str): Optional trailing hint appended outside the right
            border (default '').
      - External Sources:
          * Module constants DARK_GRAY, BG_SEL, RESET.

    Objective:
      Format one multi-column data or header row inside a duf-style rounded
      grid table with padded 1-space cell margins, vertical '│' column
      separators, optional selection highlight, and optional right-edge hint.

    Output:
      - Return (str): Single rendered ANSI table row string.
      - Side Effects: None (pure function).

    Example Output:
      '  │ /dev/sda │ WDC WD120EMFZ │ ..49A1 │ 10.9T │ HDD │ 32.1k │ 34°C │ 0 │ ● active sync │'
    """
    if col is None:
        col = DARK_GRAY
    if aligns is None:
        aligns = ['left'] * len(cells)
    bg = BG_SEL if selected else ''
    sep = f'{RESET}{bg}{col}│{RESET}{bg}' if selected else f'{col}│{RESET}'
    rendered_cells = []
    for c, w, al in zip(cells, widths, aligns):
        c_str = pad_cell(c, w, al, bg=bg)
        rendered_cells.append(f'{bg} {c_str} {RESET if bg else ""}')
    inner = sep.join(rendered_cells)
    suffix = f' {hint}' if hint else ''
    return f'{indent}{col}│{RESET}{inner}{col}│{RESET}{suffix}'


def render_full_span_row(text, total_inner_w, col=None, indent='', bg=''):
    """
    Input:
      - Parameters:
          * text (str): Banner or drawer line text (may contain ANSI escapes).
          * total_inner_w (int): Total inner width between the left and right
            outer box walls (including 1-space left/right inner margins).
          * col (str | None): ANSI border color (defaults to DARK_GRAY).
          * indent (str): Leading indentation prefix (default '').
          * bg (str): Optional ANSI background highlight SGR (default '').
      - External Sources:
          * Module constants ANSI_RE, DARK_GRAY, GRAY, RESET.

    Objective:
      Render a full-width spanned row inside a duf-style card ('│ text ... │'),
      truncating text with a gray '..' suffix if its visible width exceeds
      total_inner_w - 2 so right box borders never misalign.

    Output:
      - Return (str): Single rendered full-span ANSI row string.
      - Side Effects: None (pure function).

    Example Output:
      '  │ /dev/md0 — raid6 array · 6 member drives · 0 mismatches         │'
    """
    if col is None:
        col = DARK_GRAY
    content_w = max(0, total_inner_w - 2)
    if vis_len(text) > content_w:
        out = []
        vis = 0
        pos = 0
        for m in ANSI_RE.finditer(text):
            chunk = text[pos:m.start()]
            for ch in chunk:
                if vis >= content_w - 2:
                    break
                out.append(ch)
                vis += 1
            out.append(m.group(0))
            pos = m.end()
        if vis < content_w - 2:
            for ch in text[pos:]:
                if vis >= content_w - 2:
                    break
                out.append(ch)
                vis += 1
        text = ''.join(out) + f'{GRAY}..{RESET}'
    padded = pad_cell(text, content_w, 'left', bg=bg)
    return f'{indent}{col}│{RESET}{bg} {padded} {RESET if bg else ""}{col}│{RESET}'


def make_box(indent, title_str, body_lines, target_outer_w=0, border_col=None, sig=False, sig_animated=False):
    """
    Input:
      - Parameters:
          * indent (str): Leading whitespace prefix for every line of the box.
          * title_str (str): ANSI-styled title placed in the top border.
          * body_lines (list[str]): Content lines; literal 'SEP' inserts a
            horizontal divider ('├────┤').
          * target_outer_w (int): Minimum desired total width including indent
            and borders (default 0).
          * border_col (str | None): ANSI border color (defaults to DARK_GRAY).
          * sig (bool): Embed the ncrush ⬡/⬢ signature in the bottom-right
            border when True (default False).
          * sig_animated (bool): Animate the signature pulse when sig is True
            (default False).
      - External Sources:
          * Module constants DARK_GRAY, RESET; ncrush_sig() clock/env when
            sig=True.

    Objective:
      Render a closed rounded box ('╭─── title ───╮', '│ ... │', '├────┤',
      '╰────╯') whose right border aligns cleanly across all body lines using
      ANSI-stripped visual width measurements.

    Output:
      - Return (list[str]): Ordered list of ANSI-formatted box lines ready to
        write to stdout.
      - Side Effects: None (pure list builder; reads clock only when sig=True
        and sig_animated=True).

    Example Output:
      [
          '  ╭─── mdamn Deep Point — Confirm Hardware Action: /dev/md0 ───╮',
          '  │   Target:   Pause Active Parity Check / Scrub              │',
          '  ╰──────────────────────────────────────────────────────────⬡─╯',
      ]
    """
    if border_col is None:
        border_col = DARK_GRAY
    title_vlen = vis_len(title_str)
    max_body   = max((vis_len(ln) for ln in body_lines if ln != 'SEP'), default=0)
    min_inner  = max(0, target_outer_w - len(indent) - 2)
    inner_w    = max(min_inner, max_body + 2, title_vlen + 6)

    top_dashes = max(1, inner_w - title_vlen - 5)
    out = [f'{indent}{border_col}╭─── {RESET}{title_str}{border_col} {"─" * top_dashes}╮{RESET}']
    for ln in body_lines:
        if ln == 'SEP':
            out.append(f'{indent}{border_col}├{"─" * inner_w}┤{RESET}')
        else:
            pad = max(0, inner_w - 2 - vis_len(ln))
            out.append(f'{indent}{border_col}│{RESET} {ln}{" " * pad} {border_col}│{RESET}')
    if sig and inner_w >= 6:
        bot = (
            f'─{RESET}{ncrush_braille(animated=sig_animated)}{border_col}'
            f'{"─" * (inner_w - 4)}{RESET}{ncrush_sig(animated=sig_animated)}{border_col}─'
        )
    elif sig and inner_w >= 3:
        bot = f'{"─" * (inner_w - 2)}{RESET}{ncrush_sig(animated=sig_animated)}{border_col}─'
    else:
        bot = '─' * inner_w
    out.append(f'{indent}{border_col}╰{bot}╯{RESET}')
    return out


################################################################################
# System & Privilege Helpers
################################################################################

def run(cmd):
    """
    Input:
      - Parameters:
          * cmd (str): Shell command string to execute (e.g. 'df -hPT 2>/dev/null').
      - External Sources:
          * Subprocess execution via /bin/sh (subprocess.run with shell=True).

    Objective:
      Execute a read-only system probe command and return its captured UTF-8
      stdout text, failing open to '' on subprocess/OS errors so telemetry
      collection degrades gracefully instead of crashing the TUI.

    Output:
      - Return (str): Captured stdout string, or '' if execution raised an
        exception.
      - Side Effects: Spawns a child shell process.

    Example Output:
      '/dev/md0  ext4  44T  28T  14T  67% /mnt/data\\n'
      ''  # on failure
    """
    try:
        if isinstance(cmd, str):
            import shlex
            argv = [tok for tok in shlex.split(cmd) if tok != '2>/dev/null']
        else:
            argv = list(cmd)
        r = subprocess.run(argv, capture_output=True, text=True, timeout=15)
        return r.stdout
    except Exception:
        # Fail-open: return empty output when an optional hardware probe fails
        # so downstream parsers fall back to 'UNK'/'-' defaults cleanly.
        return ''


def read_sysfs(path, default=''):
    """
    Input:
      - Parameters:
          * path (str): Absolute sysfs file path (e.g. '/sys/block/md0/md/sync_action').
          * default (str): Fallback string returned if path cannot be read
            (default '').
      - External Sources:
          * File (read-only): sysfs attribute at path.

    Objective:
      Read a single-value Linux sysfs attribute safely, stripping surrounding
      whitespace, and return default if the file is absent or unreadable.

    Output:
      - Return (str): Stripped file text, or default on OSError.
      - Side Effects: Read-only open/read of path.

    Example Output:
      'idle'
      '0'
    """
    try:
        with open(path, 'r') as f:
            return f.read().strip()
    except OSError:
        return default


def write_sysfs(path, value):
    """
    Input:
      - Parameters:
          * path (str): Absolute kernel sysfs control file path under
            /sys/block/mdX/md/.
          * value (str | int): Control token or integer string written with a
            trailing newline.
      - External Sources:
          * Kernel sysfs control file at path (write-only, requires root).

    Objective:
      Write a single control value into a Linux MD sysfs knob, propagating
      OSError directly to the caller so action handlers report failures
      explicitly rather than swallowing them.

    Output:
      - Return (None): Returns None on successful write; raises OSError on
        permission/kernel error.
      - Side Effects: Modifies kernel MD driver state by writing value + '\\n'
        to path.

    Example Output:
      None  # wrote 'idle\\n' to /sys/block/md0/md/sync_action
    """
    with open(path, 'w') as f:
        f.write(f'{value}\n')


def kb_to_human(kb):
    """
    Input:
      - Parameters:
          * kb (int | str): Capacity value in kibibytes (KiB) as reported by
            mdadm --detail ('Array Size' / 'Used Dev Size').
      - External Sources: None.

    Objective:
      Convert a KiB count into a compact human-readable storage string using
      binary TiB ('T'), GiB ('G'), or MiB ('M') units with one decimal place,
      returning '?' if kb cannot be parsed as an integer.

    Output:
      - Return (str): Formatted capacity string (e.g. '43.7T', '931.5G',
        '512.0M') or '?' on invalid input.
      - Side Effects: None (pure function).

    Example Output:
      '43.7T'
      '931.5G'
      '?'
    """
    try:
        kb = int(kb)
    except (ValueError, TypeError):
        return '?'
    if kb > 1073741824:
        return f'{kb / 1073741824:.1f}T'
    elif kb > 1048576:
        return f'{kb / 1048576:.1f}G'
    return f'{kb / 1024:.1f}M'


def usage_bar(pct, width=10, fill_col=None):
    """
    Input:
      - Parameters:
          * pct (float | int): Completion or usage percentage (clamped to
            [0.0, 100.0]).
          * width (int): Number of inner bar cells between '[' and ']'
            (default 10).
          * fill_col (str | None): Explicit ANSI color for filled cells; None
            selects RED (>80%), YELLOW (>60%), or GREEN (<=60%).
      - External Sources:
          * Module constants GRAY, RED, YELLOW, GREEN, DARK_GRAY, RESET.

    Objective:
      Render a fixed-width ASCII progress/utilization bar ('[######....]')
      styled with threshold-aware or caller-specified ANSI colors.

    Output:
      - Return (str): ANSI-styled bar string with visible width width + 2.
      - Side Effects: None (pure function).

    Example Output:
      '[#######...]'  # ANSI-colored 67% bar with width=10
    """
    pct   = max(0.0, min(100.0, float(pct)))
    fill  = int(round(pct * width / 100.0))
    empty = width - fill
    if fill_col is None:
        fill_col = RED if pct > 80 else YELLOW if pct > 60 else GREEN
    return f'{GRAY}[{RESET}{fill_col}{"#" * fill}{DARK_GRAY}{"." * empty}{GRAY}]{RESET}'


def check_privileges():
    """
    Input:
      - Parameters: None.
      - External Sources:
          * OS user ID via os.geteuid().
          * Process argv (sys.argv) and script path (__file__).
          * PATH lookup for 'sudo' via shutil.which().
          * Filesystem symlinks /usr/local/bin/mdamn and /usr/local/bin/raid.

    Objective:
      Enforce root execution required for SMART queries and MD sysfs writes,
      and maintain the /usr/local/bin/mdamn convenience symlink when running
      as root.
      Processing rules:
        1. If euid != 0: resolve absolute script path, verify 'sudo' exists,
           and replace the current process via os.execvp('sudo', ...); fail
           closed with exit code 1 if sudo is absent or exec fails.
        2. If euid == 0: ensure /usr/local/bin/mdamn symlinks to realpath(__file__)
           and clean up any legacy /usr/local/bin/raid symlink (ignoring OSError
           on read-only /usr/local filesystems).

    Output:
      - Return (None): Returns None when already running as root; otherwise
        replaces process via os.execvp() or terminates with sys.exit(1).
      - Side Effects: May re-exec current process under sudo, write error
        messages to sys.stderr, or update symlinks in /usr/local/bin/.

    Example Output:
      None  # when invoked as root (euid == 0)
    """
    if os.geteuid() != 0:
        script_path = sys.argv[0]
        if not os.path.isabs(script_path):
            script_path = shutil.which(script_path) or os.path.abspath(__file__)
        else:
            script_path = os.path.abspath(script_path)

        if not shutil.which('sudo'):
            print(f'\n{RED}ERROR: Root privileges required and sudo is not available.{RESET}\n', file=sys.stderr)
            sys.exit(1)

        try:
            os.execvp('sudo', ['sudo', script_path] + sys.argv[1:])
        except Exception as e:
            # Fail-closed: never continue unprivileged into smartctl/sysfs
            # probes if sudo exec fails; print remediation command and exit 1.
            print(f'\n{RED}ERROR: Root privileges required.{RESET}', file=sys.stderr)
            print(f'Re-run with: {WHITE}sudo {script_path}{RESET} ({e})\n', file=sys.stderr)
            sys.exit(1)
    else:
        usr_bin = '/usr/local/bin/mdamn'
        target  = os.path.realpath(__file__)
        if not os.path.exists(usr_bin) or os.path.realpath(usr_bin) != target:
            try:
                if os.path.islink(usr_bin) or os.path.exists(usr_bin):
                    os.remove(usr_bin)
                os.symlink(target, usr_bin)
            except OSError:
                pass
        if os.path.islink('/usr/local/bin/raid'):
            try:
                os.remove('/usr/local/bin/raid')
            except OSError:
                pass


def check_deps():
    """
    Input:
      - Parameters: None.
      - External Sources:
          * PATH lookup via shutil.which() for 'mdadm', 'smartctl', 'lsblk'.

    Objective:
      Verify that all mandatory external Linux storage utilities ('mdadm',
      'smartctl', 'lsblk') are present in PATH before probing hardware; fail
      closed with an apt installation hint and exit code 1 if any is missing.

    Output:
      - Return (None): Returns None when all dependencies exist; exits with
        code 1 otherwise.
      - Side Effects: Writes missing-dependency error message to sys.stderr
        and calls sys.exit(1) on failure.

    Example Output:
      None  # all three binaries found in PATH
    """
    for cmd in ('mdadm', 'smartctl', 'lsblk'):
        if not shutil.which(cmd):
            print(f'{RED}ERROR: Missing system dependency: {cmd}{RESET}', file=sys.stderr)
            print(f'Install with: {WHITE}sudo apt install -y mdadm smartmontools util-linux{RESET}', file=sys.stderr)
            sys.exit(1)


################################################################################
# RAID & Disk Control Actions
################################################################################

def get_md_sysfs_dir(md):
    """
    Input:
      - Parameters:
          * md (str): MD array device path or short name (e.g. '/dev/md0' or 'md0').
      - External Sources: None.

    Objective:
      Map an MD array identifier to its canonical Linux kernel sysfs control
      directory '/sys/block/<mdX>/md'.

    Output:
      - Return (str): Absolute sysfs directory path for the array.
      - Side Effects: None (pure function).

    Example Output:
      '/sys/block/md0/md'
    """
    md_short = os.path.basename(md)
    return f'/sys/block/{md_short}/md'


def get_md_sync_telemetry(md):
    """
    Input:
      - Parameters:
          * md (str): MD array device path (e.g. '/dev/md0').
      - External Sources:
          * Files (read-only): /sys/block/<mdX>/md/{sync_action, sync_completed,
            sync_min, sync_max, component_size, sync_speed, sync_speed_min,
            sync_speed_max, mismatch_cnt, level, array_state, degraded}.
          * File (read-only): /proc/mdstat (parsed for active operation,
            percentage, ETA finish string, and speed).

    Objective:
      Collect live kernel parity-scrub, rebuild, and health telemetry for a
      single MD array without touching physical disks or running smartctl.
      Processing rules:
        1. Read all raw sysfs fields with safe defaults via read_sysfs().
        2. Convert numeric sysfs counters defensively to integers (defaulting
           to 0 on malformed text) and derive total_sectors = component_size * 2.
        3. Parse 'cur / total' from sync_completed; when idle with a saved
           sync_min > 0, treat sync_min as cur_sectors to reflect paused state.
        4. Scan /proc/mdstat for the array's active operation/ETA/speed line
           and compute is_paused boolean.

    Output:
      - Return (dict): Telemetry dictionary containing 19 keys:
          * sync_action (str), sync_completed (str), sync_min (int),
            sync_max (str), cur_sectors (int), total_sectors (int),
            pct (float), is_paused (bool), sync_speed_kb (int),
            speed_min_raw (str), speed_max_raw (str), mismatch (int),
            degraded (int), level (str), array_state (str),
            mdstat_op (str | None), mdstat_pct (str | None),
            mdstat_finish (str | None), mdstat_speed (str | None).
      - Side Effects: Read-only opens/reads of /sys/block/<mdX>/md/* and
        /proc/mdstat.

    Example Output:
      {
          'sync_action': 'idle',
          'sync_completed': 'none',
          'sync_min': 0,
          'sync_max': 'max',
          'cur_sectors': 0,
          'total_sectors': 23437500000,
          'pct': 0.0,
          'is_paused': False,
          'sync_speed_kb': 0,
          'speed_min_raw': '1000',
          'speed_max_raw': '200000',
          'mismatch': 0,
          'degraded': 0,
          'level': 'raid6',
          'array_state': 'clean',
          'mdstat_op': None,
          'mdstat_pct': None,
          'mdstat_finish': None,
          'mdstat_speed': None,
      }
    """
    # Step 1: Read raw MD control and status attributes from sysfs.
    sys_dir        = get_md_sysfs_dir(md)
    md_short       = os.path.basename(md)
    sync_action    = read_sysfs(f'{sys_dir}/sync_action', 'idle')
    sync_completed = read_sysfs(f'{sys_dir}/sync_completed', 'none')
    sync_min_raw   = read_sysfs(f'{sys_dir}/sync_min', '0')
    sync_max_raw   = read_sysfs(f'{sys_dir}/sync_max', 'max')
    comp_size_raw  = read_sysfs(f'{sys_dir}/component_size', '0')
    sync_speed_raw = read_sysfs(f'{sys_dir}/sync_speed', '0')
    speed_min_raw  = read_sysfs(f'{sys_dir}/sync_speed_min', '')
    speed_max_raw  = read_sysfs(f'{sys_dir}/sync_speed_max', '')
    mismatch_raw   = read_sysfs(f'{sys_dir}/mismatch_cnt', '0')
    level          = read_sysfs(f'{sys_dir}/level', '')
    array_state    = read_sysfs(f'{sys_dir}/array_state', '')
    degraded_raw   = read_sysfs(f'{sys_dir}/degraded', '0')

    # Step 2: Parse numeric counters safely with zero defaults.
    try:
        comp_kb = int(comp_size_raw)
    except ValueError:
        comp_kb = 0
    total_sectors = comp_kb * 2

    try:
        sync_min = int(sync_min_raw)
    except ValueError:
        sync_min = 0

    try:
        mismatch = int(mismatch_raw)
    except ValueError:
        mismatch = 0

    try:
        degraded = int(degraded_raw)
    except ValueError:
        degraded = 0

    try:
        sync_speed_kb = int(sync_speed_raw.split()[0])
    except (ValueError, IndexError):
        sync_speed_kb = 0

    # Step 3: Derive current sector progress and completion percentage.
    cur_sectors = 0
    m_comp = re.match(r'(\d+)\s*/\s*(\d+)', sync_completed)
    if m_comp:
        cur_sectors   = int(m_comp.group(1))
        total_sectors = int(m_comp.group(2))
    elif sync_action == 'idle' and sync_min > 0:
        cur_sectors = sync_min

    pct = (cur_sectors / total_sectors * 100.0) if total_sectors > 0 else 0.0

    # Step 4: Parse /proc/mdstat for live operation ETA and classify pause state.
    mdstat_op     = None
    mdstat_pct    = None
    mdstat_finish = None
    mdstat_speed  = None
    try:
        mdstat_lines = open('/proc/mdstat').read().splitlines()
        for i, ln in enumerate(mdstat_lines):
            if ln.startswith(md_short + ' '):
                block = '\n'.join(mdstat_lines[i:i+4])
                sm = re.search(
                    r'(recovery|resync|check|reshape|repair)\s*=\s*(\S+).*?finish=(\S+)\s+speed=(\S+)',
                    block
                )
                if sm:
                    mdstat_op     = sm.group(1)
                    mdstat_pct    = sm.group(2)
                    mdstat_finish = sm.group(3)
                    mdstat_speed  = sm.group(4)
                break
    except OSError:
        pass

    is_paused = (sync_action in ('idle', 'frozen') and sync_min > 0 and total_sectors > 0 and sync_min < total_sectors)

    return {
        'sync_action':    sync_action,
        'sync_completed': sync_completed,
        'sync_min':       sync_min,
        'sync_max':       sync_max_raw,
        'cur_sectors':    cur_sectors,
        'total_sectors':  total_sectors,
        'pct':            pct,
        'is_paused':      is_paused,
        'sync_speed_kb':  sync_speed_kb,
        'speed_min_raw':  speed_min_raw,
        'speed_max_raw':  speed_max_raw,
        'mismatch':       mismatch,
        'degraded':       degraded,
        'level':          level,
        'array_state':    array_state,
        'mdstat_op':      mdstat_op,
        'mdstat_pct':     mdstat_pct,
        'mdstat_finish':  mdstat_finish,
        'mdstat_speed':   mdstat_speed,
    }


def action_pause_check(md):
    """
    Input:
      - Parameters:
          * md (str): Target MD array device path (e.g. '/dev/md0').
      - External Sources:
          * Kernel sysfs files under /sys/block/<mdX>/md/ (read via
            get_md_sync_telemetry(), written via write_sysfs()).

    Objective:
      Pause an active parity check, repair, or resync operation on md while
      bookmarking the current 512-byte sector offset in sync_min so the scrub
      can later resume without restarting from sector 0.
      Processing rules:
        1. Return (True, ...) immediately if already paused.
        2. Return (False, ...) if sync_action is not in ('check', 'repair', 'resync').
        3. Write 'idle' to sync_action and save cur_sectors to sync_min (>0);
           catch OSError and return (False, error_msg).

    Output:
      - Return (tuple[bool, str]): (success, human-readable status message).
      - Side Effects: Writes 'idle' to /sys/block/<mdX>/md/sync_action and
        optionally writes cur_sectors to /sys/block/<mdX>/md/sync_min.

    Example Output:
      (True, '/dev/md0: Scrub paused at 42.3% (sector 9,914,062,500 / 23,437,500,000).')
      (False, '/dev/md0: No active check/scrub to pause (current sync_action: idle).')
    """
    sys_dir = get_md_sysfs_dir(md)
    tel     = get_md_sync_telemetry(md)

    if tel['sync_action'] == 'idle' and tel['is_paused']:
        return True, f"{md}: Check is already paused at {tel['pct']:.1f}% (sector {tel['sync_min']:,})."

    if tel['sync_action'] not in ('check', 'repair', 'resync'):
        return False, f"{md}: No active check/scrub to pause (current sync_action: {tel['sync_action']})."

    saved_sector = tel['cur_sectors']
    try:
        write_sysfs(f'{sys_dir}/sync_action', 'idle')
        if saved_sector > 0:
            write_sysfs(f'{sys_dir}/sync_min', str(saved_sector))
        tel_after = get_md_sync_telemetry(md)
        return True, (
            f"{md}: Scrub paused at {tel_after['pct']:.1f}% "
            f"(sector {tel_after['sync_min']:,} / {tel_after['total_sectors']:,})."
        )
    except OSError as e:
        return False, f"{md}: Failed to pause check: {e}"


def action_resume_check(md):
    """
    Input:
      - Parameters:
          * md (str): Target MD array device path (e.g. '/dev/md0').
      - External Sources:
          * Kernel sysfs files under /sys/block/<mdX>/md/ (sync_max,
            sync_action) and live telemetry via get_md_sync_telemetry().

    Objective:
      Start or resume a read-only parity check on md from its saved sync_min
      sector offset (or from 0% if sync_min is 0). Returns (True, ...) as a
      no-op if check/repair/resync/recover is already active.

    Output:
      - Return (tuple[bool, str]): (success, human-readable status message).
      - Side Effects: May write 'max' to sync_max, writes 'check' to
        sync_action, and sleeps 0.15s for kernel state propagation.

    Example Output:
      (True, '/dev/md0: Resumed check from 42.3% (sector 9,914,062,500 / 23,437,500,000).')
      (True, '/dev/md0: Started check from 0%.')
    """
    sys_dir = get_md_sysfs_dir(md)
    tel     = get_md_sync_telemetry(md)

    if tel['sync_action'] in ('check', 'repair', 'resync', 'recover'):
        return True, f"{md}: {tel['sync_action'].upper()} is already running ({tel['pct']:.1f}%)."

    try:
        if tel['sync_max'] != 'max':
            write_sysfs(f'{sys_dir}/sync_max', 'max')
        write_sysfs(f'{sys_dir}/sync_action', 'check')
        time.sleep(0.15)
        if tel['sync_min'] > 0:
            return True, (
                f"{md}: Resumed check from {tel['pct']:.1f}% "
                f"(sector {tel['sync_min']:,} / {tel['total_sectors']:,})."
            )
        return True, f"{md}: Started check from 0%."
    except OSError as e:
        return False, f"{md}: Failed to resume check: {e}"


def action_start_full_check(md):
    """
    Input:
      - Parameters:
          * md (str): Target MD array device path (e.g. '/dev/md0').
      - External Sources:
          * Kernel sysfs files under /sys/block/<mdX>/md/ (sync_action,
            sync_min, sync_max).

    Objective:
      Reset any bookmarked sync_min offset back to 0 and initiate a fresh
      full-surface read-only parity check across 100% of md. Stops any
      non-idle sync_action first before resetting bounds.

    Output:
      - Return (tuple[bool, str]): (success, human-readable status message).
      - Side Effects: Writes 'idle' (if active), '0' to sync_min, 'max' to
        sync_max, and 'check' to sync_action; sleeps up to 0.25s total.

    Example Output:
      (True, '/dev/md0: Reset sync_min=0 and started full parity check from 0.0%.')
      (False, '/dev/md0: Failed to start full check: [Errno 13] Permission denied')
    """
    sys_dir = get_md_sysfs_dir(md)
    tel     = get_md_sync_telemetry(md)

    try:
        if tel['sync_action'] != 'idle':
            write_sysfs(f'{sys_dir}/sync_action', 'idle')
            time.sleep(0.1)
        write_sysfs(f'{sys_dir}/sync_min', '0')
        write_sysfs(f'{sys_dir}/sync_max', 'max')
        write_sysfs(f'{sys_dir}/sync_action', 'check')
        time.sleep(0.15)
        return True, f"{md}: Reset sync_min=0 and started full parity check from 0.0%."
    except OSError as e:
        return False, f"{md}: Failed to start full check: {e}"


def action_stop_reset_check(md):
    """
    Input:
      - Parameters:
          * md (str): Target MD array device path (e.g. '/dev/md0').
      - External Sources:
          * Kernel sysfs files under /sys/block/<mdX>/md/ (sync_action,
            sync_min, sync_max).

    Objective:
      Immediately halt any running parity scrub/check on md and clear the
      saved sector bookmark (sync_min='0', sync_max='max') without modifying
      array data or superblocks.

    Output:
      - Return (tuple[bool, str]): (success, human-readable status message).
      - Side Effects: Writes 'idle' to sync_action, '0' to sync_min, and
        'max' to sync_max.

    Example Output:
      (True, '/dev/md0: Stopped check and reset saved position (sync_min=0).')
    """
    sys_dir = get_md_sysfs_dir(md)
    try:
        write_sysfs(f'{sys_dir}/sync_action', 'idle')
        write_sysfs(f'{sys_dir}/sync_min', '0')
        write_sysfs(f'{sys_dir}/sync_max', 'max')
        return True, f"{md}: Stopped check and reset saved position (sync_min=0)."
    except OSError as e:
        return False, f"{md}: Failed to stop/reset check: {e}"


def action_start_repair(md):
    """
    Input:
      - Parameters:
          * md (str): Target MD array device path (e.g. '/dev/md0').
      - External Sources:
          * Kernel sysfs files under /sys/block/<mdX>/md/ (sync_action) and
            live telemetry via get_md_sync_telemetry().

    Objective:
      Trigger a kernel MD 'repair' scrub that reads all stripes and rewrites
      parity blocks wherever parity mismatches are encountered. Halts any
      currently active operation first before writing 'repair'.

    Output:
      - Return (tuple[bool, str]): (success, human-readable status message).
      - Side Effects: Writes 'idle' (if active) then 'repair' to
        /sys/block/<mdX>/md/sync_action; sleeps up to 0.25s; kernel driver
        will write corrected parity blocks if mismatches exist.

    Example Output:
      (True, '/dev/md0: Started parity repair scrub.')
      (False, '/dev/md0: Failed to start repair scrub: [Errno 16] Device or resource busy')
    """
    sys_dir = get_md_sysfs_dir(md)
    tel     = get_md_sync_telemetry(md)
    try:
        if tel['sync_action'] != 'idle':
            write_sysfs(f'{sys_dir}/sync_action', 'idle')
            time.sleep(0.1)
        write_sysfs(f'{sys_dir}/sync_action', 'repair')
        time.sleep(0.15)
        return True, f"{md}: Started parity repair scrub."
    except OSError as e:
        return False, f"{md}: Failed to start repair scrub: {e}"


def action_set_speed(md, min_kb, max_kb, label):
    """
    Input:
      - Parameters:
          * md (str): Target MD array device path (e.g. '/dev/md0').
          * min_kb (int): Guaranteed minimum scrub speed floor in KB/s per disk.
          * max_kb (int): Maximum scrub speed ceiling in KB/s per disk.
          * label (str): Human-readable profile name included in the status text.
      - External Sources:
          * Kernel sysfs files /sys/block/<mdX>/md/sync_speed_min and
            /sys/block/<mdX>/md/sync_speed_max.

    Objective:
      Apply an MD array background sync/scrub throughput profile by updating
      both per-array sysfs speed limits atomically in sequence.

    Output:
      - Return (tuple[bool, str]): (success, human-readable status message).
      - Side Effects: Writes min_kb to sync_speed_min and max_kb to
        sync_speed_max under /sys/block/<mdX>/md/.

    Example Output:
      (True, '/dev/md0: Set scrub speed profile to Quiet (50 MB/s max) (1,000 – 50,000 KB/s).')
    """
    sys_dir = get_md_sysfs_dir(md)
    try:
        write_sysfs(f'{sys_dir}/sync_speed_min', str(min_kb))
        write_sysfs(f'{sys_dir}/sync_speed_max', str(max_kb))
        return True, f"{md}: Set scrub speed profile to {label} ({min_kb:,} – {max_kb:,} KB/s)."
    except OSError as e:
        return False, f"{md}: Failed to set speed limits: {e}"


def action_disk_selftest(dev, test_type):
    """
    Input:
      - Parameters:
          * dev (str): Block device path (e.g. '/dev/sda').
          * test_type (str): SMART self-test mode: 'short', 'long', or 'abort'.
      - External Sources:
          * Subprocess command: 'smartctl -X <dev>' (for abort) or
            'smartctl -t <test_type> <dev>' with a 10-second timeout.

    Objective:
      Instruct drive firmware via smartctl to start a background SMART offline
      self-test ('short' or 'long') or abort an active test ('abort'), returning
      a structured (ok, message) tuple suitable for the TUI status banner.
      Processing rules:
        1. Treat returncode == 0 or stdout containing 'Testing has begun' /
           'aborted' as success (smartctl bitmask exit codes can be non-zero
           even when a test starts).
        2. On failure or TimeoutExpired/Exception, return (False, concise error)
           without crashing the interactive session.

    Output:
      - Return (tuple[bool, str]): (success, human-readable status message).
      - Side Effects: Spawns smartctl subprocess which sends an ATA/NVMe SMART
        self-test or abort command to the target drive firmware.

    Example Output:
      (True, '/dev/sda: Started SMART short background self-test.')
      (True, '/dev/sda: Aborted running SMART self-test.')
      (False, '/dev/sda: SMART command returned: Short offline self test failed')
    """
    cmd = ['smartctl', '-X', str(dev)] if test_type == 'abort' else ['smartctl', '-t', str(test_type), str(dev)]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        if r.returncode == 0 or 'Testing has begun' in r.stdout or 'aborted' in r.stdout.lower():
            if test_type == 'abort':
                return True, f"{dev}: Aborted running SMART self-test."
            return True, f"{dev}: Started SMART {test_type} background self-test."
        err = (r.stdout + ' ' + r.stderr).strip().splitlines()[-1] if (r.stdout or r.stderr) else 'smartctl error'
        return False, f"{dev}: SMART command returned: {err[:60]}"
    except Exception as e:
        # Fail-open: surface subprocess/timeout errors in the TUI status banner
        # rather than terminating the interactive session.
        return False, f"{dev}: Failed to run smartctl: {e}"


################################################################################
# Info Gathering (Generic Hardware Discovery + Parallel SMART)
################################################################################

def format_eta(min_str):
    """
    Input:
      - Parameters:
          * min_str (str): Remaining duration token from /proc/mdstat
            (e.g. '742.5min').
      - External Sources:
          * Local wall-clock time via datetime.now().

    Objective:
      Convert a /proc/mdstat finish duration in minutes into a compact
      human-readable remaining duration paired with an estimated completion
      timestamp (e.g. '12h 22m (ETA: Dec 19, 14:30)'). Returns min_str
      unchanged if parsing as float fails.

    Output:
      - Return (str): Formatted duration and ETA string, or raw min_str on
        ValueError.
      - Side Effects: None (read-only system clock access).

    Example Output:
      '1d 4h (ETA: Dec 20, 06:15)'
      '3h 15m (ETA: Dec 19, 05:30)'
      '42m (ETA: Dec 19, 02:57)'
    """
    try:
        minutes  = float(min_str.replace('min', ''))
        days     = int(minutes // 1440)
        hours    = int((minutes % 1440) // 60)
        mins_rem = int(minutes % 60)
        eta_date = datetime.now() + timedelta(minutes=minutes)
        eta_str  = eta_date.strftime("%b %d, %H:%M")

        if days > 0:
            return f"{days}d {hours}h (ETA: {eta_str})"
        elif hours > 0:
            return f"{hours}h {mins_rem}m (ETA: {eta_str})"
        return f"{mins_rem}m (ETA: {eta_str})"
    except ValueError:
        return min_str


def get_raids():
    """
    Input:
      - Parameters: None.
      - External Sources:
          * File (read-only): /proc/mdstat.

    Objective:
      Discover all active Linux MDADM software RAID devices by scanning
      /proc/mdstat for lines starting with 'md<N> :'. Returns an empty list
      if /proc/mdstat does not exist or cannot be opened.

    Output:
      - Return (list[str]): Sorted list of '/dev/md<N>' device paths.
      - Side Effects: Read-only open/read of /proc/mdstat.

    Example Output:
      ['/dev/md0', '/dev/md1']
      []
    """
    raids = []
    try:
        for line in open('/proc/mdstat'):
            if re.match(r'^md\d+\s*:', line):
                raids.append('/dev/' + line.split(':')[0].strip())
    except OSError:
        pass
    return sorted(raids)


def strip_partition_suffix(dev):
    """
    Input:
      - Parameters:
          * dev (str): Block device or partition path (e.g. '/dev/sda1',
            '/dev/nvme0n1p2', '/dev/sdb').
      - External Sources: None.

    Objective:
      Normalize a Linux partition path back to its parent whole-disk device
      path, handling 'p<N>' suffixes on NVMe/MMC/loop devices and trailing
      digits on SATA/SCSI/virtio devices.

    Output:
      - Return (str): Parent whole-disk device path.
      - Side Effects: None (pure function).

    Example Output:
      '/dev/nvme0n1'  # from '/dev/nvme0n1p2'
      '/dev/sda'      # from '/dev/sda1'
    """
    if re.match(r'^/dev/(nvme\d+n\d+|mmcblk\d+|loop\d+)p\d+$', dev):
        return re.sub(r'p\d+$', '', dev)
    return re.sub(r'\d+$', '', dev)


def get_all_devs(lsblk_map):
    """
    Input:
      - Parameters:
          * lsblk_map (dict[str, dict]): Mapping of '/dev/<name>' to raw lsblk
            blockdevice dicts returned by get_lsblk_map().
      - External Sources: None.

    Objective:
      Select all physical whole-disk block devices from lsblk_map by filtering
      to entries with type == 'disk' and excluding virtual/software devices
      (md, mapper, loop, zram, ram, dm-*).

    Output:
      - Return (list[str]): Sorted list of physical '/dev/<disk>' paths.
      - Side Effects: None (pure function).

    Example Output:
      ['/dev/nvme0n1', '/dev/sda', '/dev/sdb', '/dev/sdc']
    """
    devs = []
    for dev, blk in sorted(lsblk_map.items()):
        if blk.get('type') == 'disk' and not re.match(r'^/dev/(md|mapper|loop|zram|ram|dm-)', dev):
            devs.append(dev)
    return devs


def get_disk_type(dev):
    """
    Input:
      - Parameters:
          * dev (str): Physical whole-disk device path (e.g. '/dev/sda',
            '/dev/nvme0n1').
      - External Sources:
          * File (read-only): /sys/block/<base>/queue/rotational (for non-NVMe
            devices).

    Objective:
      Classify a physical drive as 'NVMe', 'HDD', 'SSD', or 'UNK' using its
      device name prefix and Linux block queue rotational flag ('1' -> HDD,
      otherwise SSD).

    Output:
      - Return (str): One of 'NVMe', 'HDD', 'SSD', or 'UNK'.
      - Side Effects: Read-only open/read of /sys/block/<base>/queue/rotational.

    Example Output:
      'NVMe'
      'HDD'
      'SSD'
    """
    base = os.path.basename(dev)
    if base.startswith('nvme'):
        return 'NVMe'
    try:
        rot = open(f'/sys/block/{base}/queue/rotational').read().strip()
        return 'HDD' if rot == '1' else 'SSD'
    except OSError:
        return 'UNK'


def get_lsblk_map():
    """
    Input:
      - Parameters: None.
      - External Sources:
          * Subprocess command: 'lsblk -J -o NAME,SIZE,TYPE,FSTYPE,MOUNTPOINT,
            MODEL,SERIAL,REV,ROTA,TRAN 2>/dev/null' via run().

    Objective:
      Query the host block-device topology as JSON via lsblk and index top-level
      blockdevice entries by their '/dev/<name>' path. Fails open to {} if
      lsblk output is empty or malformed JSON.

    Output:
      - Return (dict[str, dict]): Mapping from '/dev/<name>' to raw lsblk
        blockdevice object ({} on failure).
      - Side Effects: Spawns lsblk subprocess via run().

    Example Output:
      {
          '/dev/sda': {'name': 'sda', 'size': '10.9T', 'type': 'disk', 'model': 'WDC WD120EMFZ', 'children': [...]},
      }
    """
    out = run('lsblk -J -o NAME,SIZE,TYPE,FSTYPE,MOUNTPOINT,MODEL,SERIAL,REV,ROTA,TRAN 2>/dev/null')
    dev_map = {}
    try:
        data = json.loads(out)
        for blk in data.get('blockdevices', []):
            name = blk.get('name', '')
            if name:
                dev_map[f'/dev/{name}'] = blk
    except Exception:
        # Fail-open: malformed or empty lsblk JSON yields an empty device map
        # rather than crashing startup.
        pass
    return dev_map


def get_disks_from_lsblk(lsblk_map, filter_devs):
    """
    Input:
      - Parameters:
          * lsblk_map (dict[str, dict]): Block device map from get_lsblk_map().
          * filter_devs (iterable[str]): Whole-disk or partition device paths
            to include (normalized via strip_partition_suffix()).
      - External Sources:
          * Indirect read of /sys/block/<base>/queue/rotational via
            get_disk_type().

    Objective:
      Build normalized disk descriptor records (model, dev, size, type) for
      each unique parent disk in filter_devs present in lsblk_map, stripping
      redundant 'ATA '/'NVMe '/'SCSI '/'General ' vendor prefixes and
      collapsing repeated whitespace in model strings.

    Output:
      - Return (list[dict]): Sorted list of dicts with keys 'model', 'dev',
        'size', and 'type'.
      - Side Effects: Read-only sysfs rotational reads via get_disk_type().

    Example Output:
      [
          {'model': 'WDC WD120EMFZ-11A6JA0', 'dev': '/dev/sda', 'size': '10.9T', 'type': 'HDD'},
      ]
    """
    disks      = []
    filter_set = {strip_partition_suffix(d) for d in filter_devs}

    for dev in sorted(filter_set):
        blk = lsblk_map.get(dev)
        if not blk:
            continue
        raw_model = (blk.get('model') or 'Unknown').strip()
        raw_model = re.sub(r'^(ATA|NVMe|SCSI|General)\s+', '', raw_model, flags=re.I).strip()
        model     = re.sub(r'\s+', ' ', raw_model) or 'Unknown'
        size      = (blk.get('size') or '?').strip()
        disks.append({
            'model': model,
            'dev':   dev,
            'size':  size,
            'type':  get_disk_type(dev),
        })

    return disks


def get_smart_info(dev):
    """
    Input:
      - Parameters:
          * dev (str): Whole-disk block device path (e.g. '/dev/sda',
            '/dev/nvme0n1').
      - External Sources:
          * Subprocess command: 'smartctl --all <dev> 2>/dev/null' via run().

    Objective:
      Parse comprehensive ATA/SATA and NVMe SMART telemetry from smartctl
      output into a uniform dictionary used by both Overview cells and the
      L1/L2 Drive Inspector.
      Processing rules:
        1. Seed all 19 fields with safe defaults (0 / 'UNK' / []).
        2. Parse drive identity and health header lines (Serial Number,
           Firmware Version, Rotation Rate, Form Factor, SATA Version, Sector
           Size, overall health status).
        3. Parse standard 10+ column ATA SMART attribute rows (numeric ID +
           hex flag in column 2) into attrs[] and extract temperature,
           uncorrectable/pending/reallocated sectors, POH, cycle counts, and
           UDMA CRC errors.
        4. Apply NVMe text fallbacks for Power On Hours, Temperature, and
           Media and Data Integrity Errors, and collect '#<N>' self-test log
           entries.

    Output:
      - Return (dict): SMART telemetry dict with keys:
          * temp (int), uncorr (int), pend (int), realloc (int), poh (int),
            serial (str), firmware (str), health (str), rotation (str),
            form_factor (str), sata_ver (str), sector_size (str),
            power_cycles (int), load_cycles (int), start_stop (int),
            udma_crc (int), attrs (list[dict]), selftests (list[str]),
            raw_out (str).
      - Side Effects: Spawns smartctl subprocess via run().

    Example Output:
      {
          'temp': 34,
          'uncorr': 0,
          'pend': 0,
          'realloc': 0,
          'poh': 32140,
          'serial': '9JG49A1T',
          'firmware': '81.00A81',
          'health': 'PASSED',
          'rotation': '5400 rpm',
          'form_factor': '3.5 inches',
          'sata_ver': 'SATA 3.2, 6.0 Gb/s',
          'sector_size': '512 bytes logical, 4096 bytes physical',
          'power_cycles': 41,
          'load_cycles': 612,
          'start_stop': 48,
          'udma_crc': 0,
          'attrs': [{'id': 5, 'name': 'Reallocated_Sector_Ct', 'value': '100', 'worst': '100', 'thresh': '005', 'raw': '0', 'raw_int': 0}],
          'selftests': ['# 1  Short offline  Completed without error  00%  32100  -'],
          'raw_out': 'smartctl 7.4 ...',
      }
    """
    # Step 1: Run smartctl and initialize default telemetry record.
    out  = run(f'smartctl --all {dev} 2>/dev/null')
    info = {
        'temp':         0,
        'uncorr':       0,
        'pend':         0,
        'realloc':      0,
        'poh':          0,
        'serial':       'UNK',
        'firmware':     'UNK',
        'health':       'UNK',
        'rotation':     'UNK',
        'form_factor':  'UNK',
        'sata_ver':     'UNK',
        'sector_size':  'UNK',
        'power_cycles': 0,
        'load_cycles':  0,
        'start_stop':   0,
        'udma_crc':     0,
        'attrs':        [],
        'selftests':    [],
        'raw_out':      out,
    }

    for line in out.splitlines():
        s = line.strip()
        f = s.split()

        # Step 2: Parse drive identity, interface, and overall SMART health headers.
        if line.startswith('Serial Number:') and info['serial'] == 'UNK':
            info['serial'] = line.split(':', 1)[1].strip()
        elif line.startswith('Firmware Version:'):
            info['firmware'] = line.split(':', 1)[1].strip()
        elif line.startswith('Rotation Rate:'):
            info['rotation'] = line.split(':', 1)[1].strip()
        elif line.startswith('Form Factor:'):
            info['form_factor'] = line.split(':', 1)[1].strip()
        elif line.startswith('SATA Version is:'):
            info['sata_ver'] = line.split(':', 1)[1].strip()
        elif line.startswith('Sector Sizes:') or line.startswith('Sector Size:'):
            info['sector_size'] = line.split(':', 1)[1].strip()
        elif 'overall-health self-assessment test result:' in line.lower():
            info['health'] = line.split(':', 1)[1].strip()
        elif line.startswith('SMART Health Status:'):
            info['health'] = line.split(':', 1)[1].strip()

        # Step 3: Parse tabular ATA SMART attribute rows and populate key counters.
        if len(f) >= 10 and f[0].isdigit() and re.match(r'^0x[0-9a-fA-F]+$', f[2]):
            attr_id   = int(f[0])
            attr_name = f[1]
            val       = f[3]
            worst     = f[4]
            thresh    = f[5]
            raw_str   = ' '.join(f[9:])
            raw_int_m = re.match(r'^(\d+)', f[9])
            raw_int   = int(raw_int_m.group(1)) if raw_int_m else 0

            info['attrs'].append({
                'id':      attr_id,
                'name':    attr_name,
                'value':   val,
                'worst':   worst,
                'thresh':  thresh,
                'raw':     raw_str,
                'raw_int': raw_int,
            })

            al = attr_name.lower()
            if 'temperature_celsius' in al or 'airflow_temperature' in al:
                if not info['temp'] and raw_int > 0:
                    info['temp'] = raw_int
            elif 'offline_uncorrectable' in al:
                info['uncorr'] = raw_int
            elif 'current_pending_sector' in al:
                info['pend'] = raw_int
            elif 'reallocated_sector_ct' in al:
                info['realloc'] = raw_int
            elif 'power_on_hours' in al:
                info['poh'] = raw_int
            elif 'power_cycle_count' in al:
                info['power_cycles'] = raw_int
            elif 'load_cycle_count' in al:
                info['load_cycles'] = raw_int
            elif 'start_stop_count' in al:
                info['start_stop'] = raw_int
            elif 'udma_crc_error_count' in al:
                info['udma_crc'] = raw_int

        # Step 4: Parse NVMe text-format counters and SMART self-test log lines.
        if re.search(r'Power On Hours', line, re.I) and not info['poh']:
            try:
                info['poh'] = int(re.sub(r'[^\d]', '', f[-1]))
            except ValueError:
                pass
        elif re.search(r'^Temperature:\s+(\d+)\s+Celsius', line, re.I) and not info['temp']:
            m_t = re.search(r'(\d+)\s+Celsius', line, re.I)
            if m_t:
                info['temp'] = int(m_t.group(1))
        elif re.search(r'^Media and Data Integrity Errors:', line, re.I):
            try:
                info['uncorr'] = int(re.sub(r'[^\d]', '', f[-1]))
            except ValueError:
                pass

        if s.startswith('#') and len(f) >= 6 and f[1].isdigit():
            info['selftests'].append(s)

    return info


def get_member_states(md_info):
    """
    Input:
      - Parameters:
          * md_info (str): Full stdout output of 'mdadm --detail <md>'.
      - External Sources: None.

    Objective:
      Extract the per-member MDADM state text (e.g. 'active sync', 'spare',
      'faulty') for every non-md device listed in mdadm --detail, indexing each
      entry by both its exact member path (partition or disk) and its stripped
      whole-disk path.

    Output:
      - Return (dict[str, str]): Mapping from device/partition path to MDADM
        member state string.
      - Side Effects: None (pure function).

    Example Output:
      {'/dev/sda1': 'active sync', '/dev/sda': 'active sync'}
    """
    states = {}
    for line in md_info.splitlines():
        m = re.search(r'((?:active|spare|faulty|rebuild|resync|writemostly)[^/]*)(/dev/(?!md)\S+)', line)
        if m:
            state = m.group(1).strip()
            dev   = m.group(2).strip()
            states[dev] = state
            states[strip_partition_suffix(dev)] = state
    return states


def filter_devs(all_devs, remove):
    """
    Input:
      - Parameters:
          * all_devs (list[str]): Candidate physical disk paths.
          * remove (iterable[str]): RAID member device/partition paths to
            exclude.
      - External Sources: None.

    Objective:
      Subtract RAID member drives from the full physical drive list by
      comparing whole-disk base paths (via strip_partition_suffix()), leaving
      only standalone non-RAID disks.

    Output:
      - Return (list[str]): Filtered device paths preserving order of all_devs.
      - Side Effects: None (pure function).

    Example Output:
      ['/dev/nvme0n1']  # after excluding RAID member '/dev/sda1', '/dev/sdb1'
    """
    remove_bases = {strip_partition_suffix(d) for d in remove}
    return [d for d in all_devs if strip_partition_suffix(d) not in remove_bases]


def parse_df_for_md(md, df_out):
    """
    Input:
      - Parameters:
          * md (str): MD array device path (e.g. '/dev/md0').
          * df_out (str): Full stdout text from 'df -hPT'.
      - External Sources: None.

    Objective:
      Locate the mounted filesystem row matching md (or a partition '<md>p*')
      in df -hPT output and return its mountpoint, filesystem type, capacity,
      usage, availability, and numeric usage percentage. Returns '-' / 0.0
      defaults if the array is unmounted.

    Output:
      - Return (dict): Filesystem usage dictionary with 6 keys:
          * mount_pt (str), fstype (str), pct (float), used (str),
            avail (str), total (str).
      - Side Effects: None (pure function).

    Example Output:
      {
          'mount_pt': '/mnt/shin6',
          'fstype': 'ext4',
          'pct': 67.0,
          'used': '28T',
          'avail': '14T',
          'total': '44T',
      }
    """
    mount_pt  = '-'
    pct_val   = 0.0
    used_str  = '-'
    avail_str = '-'
    tot_str   = '-'
    fstype    = '-'
    for line in df_out.splitlines():
        parts = line.split()
        if len(parts) >= 7 and (parts[0] == md or parts[0].startswith(md + 'p')):
            fstype    = parts[1]
            tot_str   = parts[2]
            used_str  = parts[3]
            avail_str = parts[4]
            pct_s     = parts[5].rstrip('%')
            mount_pt  = parts[6]
            try:
                pct_val = float(pct_s)
            except ValueError:
                pct_val = 0.0
            break
    return {
        'mount_pt': mount_pt,
        'fstype':   fstype,
        'pct':      pct_val,
        'used':     used_str,
        'avail':    avail_str,
        'total':    tot_str,
    }


def parse_raid_summary(md, md_info, df_out):
    """
    Input:
      - Parameters:
          * md (str): MD array device path (e.g. '/dev/md0').
          * md_info (str): Full stdout output of 'mdadm --detail <md>'.
          * df_out (str): Full stdout output of 'df -hPT'.
      - External Sources:
          * Kernel sysfs & /proc/mdstat telemetry via get_md_sync_telemetry(md).
          * Module ANSI color constants RED, GREEN, YELLOW, CYAN, GRAY, RESET.

    Objective:
      Combine static mdadm --detail metadata, df mount utilization, and live
      kernel sync telemetry into the unified RAID summary record consumed by
      both Overview cards and the Focused RAID Inspector.
      Processing rules:
        1. Extract RAID level, device counts, state, layout, chunk size, UUID,
           events, array size, and used dev size from md_info.
        2. Merge df mount telemetry and live get_md_sync_telemetry(md).
        3. Classify display state and ANSI color (DEGRADED/ACTIVE/CLEAN,
           overridden by CHECKING/REPAIRING/REBUILDING/PAUSED when a scrub or
           sync is active or bookmarked) and build the inline sync_str banner.
        4. Compute the anomaly flag when mismatches > 0, array is degraded or
           rebuilding/repairing, or active != total devices.

    Output:
      - Return (dict): RAID summary dictionary with 22 keys:
          * md, md_info, level, total, active, working, failed, spare,
            state_raw, su, state_col, size, dev_size, layout, chunk_size,
            uuid, events, mismatch, df, sync_tel, sync_str, anomaly.
      - Side Effects: Read-only sysfs and /proc/mdstat reads via
        get_md_sync_telemetry(md).

    Example Output:
      {
          'md': '/dev/md0',
          'level': 'raid6',
          'total': '6',
          'active': '6',
          'su': 'ACTIVE',
          'size': '43.7T',
          'mismatch': 0,
          'anomaly': False,
          ...
      }
    """
    # Step 1: Parse static metadata fields and sizes from mdadm --detail output.
    def field(label):
        """Input: label (str) -> Objective: Extract colon-delimited value for label from md_info -> Output: str."""
        for line in md_info.splitlines():
            if label in line and ':' in line:
                return line.split(':', 1)[1].strip()
        return ''

    level      = field('Raid Level')
    total      = field('Total Devices')
    active     = field('Active Devices')
    working    = field('Working Devices')
    failed     = field('Failed Devices')
    spare      = field('Spare Devices')
    state      = field('State :')
    layout     = field('Layout')
    chunk_size = field('Chunk Size')
    uuid       = field('UUID')
    events     = field('Events')

    m_size = re.search(r'Array Size\s*:\s*(\d+)', md_info)
    size   = kb_to_human(m_size.group(1)) if m_size else '?'

    m_used = re.search(r'Used Dev Size\s*:\s*(\d+)', md_info)
    dev_sz = kb_to_human(m_used.group(1)) if m_used else '?'

    # Step 2: Gather df mount usage and live kernel sync/scrub telemetry.
    df_info  = parse_df_for_md(md, df_out)
    sync_tel = get_md_sync_telemetry(md)
    mismatch = sync_tel['mismatch']

    # Step 3: Classify display state badge and format active/paused scrub banner.
    su = state.upper()
    if   'DEGRADED' in su: state_col, su = RED,    'DEGRADED'
    elif 'ACTIVE'   in su: state_col, su = GREEN,  'ACTIVE'
    elif 'CLEAN'    in su: state_col, su = GREEN,  'CLEAN'
    else:                  state_col     = GRAY

    sync_str = ''
    op = sync_tel['mdstat_op'] or (
        sync_tel['sync_action'] if sync_tel['sync_action'] not in ('idle', '') else None
    )

    if op:
        pct_display = sync_tel['mdstat_pct'] or f"{sync_tel['pct']:.1f}%"
        eta_display = format_eta(sync_tel['mdstat_finish']) if sync_tel['mdstat_finish'] else ''
        spd_mb      = f"{sync_tel['sync_speed_kb'] / 1024:.1f} MB/s" if sync_tel['sync_speed_kb'] else ''
        if op == 'check':
            state_col, su = CYAN, 'CHECKING'
            extra = ' · '.join(x for x in (spd_mb, eta_display) if x)
            sync_str = f'{GRAY}Scrub:{RESET} {usage_bar(sync_tel["pct"], 10, CYAN)} {CYAN}{pct_display}{RESET}'
            if extra:
                sync_str += f' {GRAY}({extra}){RESET}'
        elif op == 'repair':
            state_col, su = YELLOW, 'REPAIRING'
            extra = ' · '.join(x for x in (spd_mb, eta_display) if x)
            sync_str = f'{GRAY}Repair:{RESET} {usage_bar(sync_tel["pct"], 10, YELLOW)} {YELLOW}{pct_display}{RESET}'
            if extra:
                sync_str += f' {GRAY}({extra}){RESET}'
        else:
            state_col, su = YELLOW, 'REBUILDING'
            extra = ' · '.join(x for x in (spd_mb, eta_display) if x)
            sync_str = f'{GRAY}Sync:{RESET} {usage_bar(sync_tel["pct"], 10, YELLOW)} {YELLOW}{pct_display}{RESET}'
            if extra:
                sync_str += f' {GRAY}({extra}){RESET}'
    elif sync_tel['is_paused']:
        state_col, su = YELLOW, 'PAUSED'
        sync_str = (
            f'{GRAY}Scrub:{RESET} {usage_bar(sync_tel["pct"], 10, YELLOW)} '
            f'{YELLOW}{sync_tel["pct"]:.1f}% paused (sector {sync_tel["sync_min"]:,}){RESET}'
        )

    # Step 4: Evaluate health anomaly flag and return unified RAID summary dict.
    anomaly = (
        mismatch != 0
        or su in ('DEGRADED', 'REBUILDING', 'REPAIRING')
        or (active.isdigit() and total.isdigit() and active != total)
    )

    return {
        'md':         md,
        'md_info':    md_info,
        'level':      level,
        'total':      total,
        'active':     active,
        'working':    working,
        'failed':     failed,
        'spare':      spare,
        'state_raw':  state,
        'su':         su,
        'state_col':  state_col,
        'size':       size,
        'dev_size':   dev_sz,
        'layout':     layout,
        'chunk_size': chunk_size,
        'uuid':       uuid,
        'events':     events,
        'mismatch':   mismatch,
        'df':         df_info,
        'sync_tel':   sync_tel,
        'sync_str':   sync_str,
        'anomaly':    anomaly,
    }


def collect_full_telemetry(on_progress=None):
    """
    Input:
      - Parameters:
          * on_progress (callable | None): Optional spinner callback accepting
            keyword arguments pct (int) and detail (str).
      - External Sources:
          * Subprocesses: 'df -hPT', 'lsblk -J ...', 'smartctl --all <dev>'
            (parallelized up to 16 workers), 'mdadm --detail <md>'.
          * Files (read-only): /proc/mdstat, /sys/block/<mdX>/md/*,
            /sys/block/<dev>/queue/rotational.
          * Local wall-clock via datetime.now().

    Objective:
      Perform a full hardware discovery and telemetry snapshot across all
      Linux MDADM arrays and physical drives with live per-drive progress
      updates for the startup and interactive 'R' spinners.
      Processing rules:
        1. Collect df, lsblk topology, physical disks, and active /proc/mdstat
           arrays.
        2. Probe SMART telemetry across all unique physical disks concurrently
           using ThreadPoolExecutor + as_completed(), reporting incremental
           progress as each drive responds.
        3. For each MD array, run mdadm --detail, enrich every member drive
           with SMART data plus per-slot sysfs slot/errors/state, and exclude
           member drives from the standalone disk pool.
        4. Assemble remaining standalone disks and return the timestamped
           telemetry bundle.

    Output:
      - Return (dict): Complete telemetry snapshot with 4 keys:
          * raids (list[dict]): Enriched RAID summaries (each with 'disks').
          * standalone (list[dict]): Enriched non-RAID physical disks.
          * df_out (str): Raw 'df -hPT' stdout cached for fast refreshes.
          * updated_at (str): Local timestamp 'YYYY-MM-DD HH:MM:SS'.
      - Side Effects: Spawns df, lsblk, smartctl, and mdadm subprocesses;
        invokes on_progress callback when supplied.

    Example Output:
      {
          'raids': [{'md': '/dev/md0', 'level': 'raid6', 'disks': [...], ...}],
          'standalone': [{'dev': '/dev/nvme0n1', 'model': 'Samsung 990 PRO', ...}],
          'df_out': 'Filesystem Type Size Used Avail Use% Mounted on\\n...',
          'updated_at': '2026-12-19 02:15:00',
      }
    """
    # Step 1: Discover filesystems, block devices, and active MD arrays.
    if on_progress:
        on_progress(pct=8, detail='lsblk & /proc/mdstat')
    df_out     = run('df -hPT 2>/dev/null')
    lsblk_map  = get_lsblk_map()
    all_devs   = get_all_devs(lsblk_map)
    raids      = get_raids()
    non_raid   = list(all_devs)

    # Step 2: Probe SMART telemetry across all physical drives in parallel.
    all_disk_objs = get_disks_from_lsblk(lsblk_map, all_devs)
    unique_devs   = sorted({d['dev'] for d in all_disk_objs})
    total_steps   = max(1, len(unique_devs) + len(raids))
    done_steps    = 0
    smart_cache   = {}
    if unique_devs:
        if on_progress:
            on_progress(pct=15, detail=f'SMART ({len(unique_devs)} drives)')
        done_drives = 0
        with ThreadPoolExecutor(max_workers=min(16, len(unique_devs))) as pool:
            fmap = {pool.submit(get_smart_info, dev): dev for dev in unique_devs}
            for fut in as_completed(fmap):
                dev = fmap[fut]
                smart_cache[dev] = fut.result()
                done_drives += 1
                done_steps += 1
                if on_progress:
                    on_progress(
                        pct=15 + int((done_steps / total_steps) * 80),
                        detail=f'SMART {dev} ({done_drives}/{len(unique_devs)})',
                    )

    # Step 3: Inspect each MD array via mdadm --detail and enrich member disks.
    raid_list = []
    for md in raids:
        if on_progress:
            on_progress(pct=15 + int((done_steps / total_steps) * 80), detail=f'mdadm {md}')
        md_info = run(f'mdadm --detail {md} 2>/dev/null')
        done_steps += 1
        if not md_info.strip():
            continue

        r_sum    = parse_raid_summary(md, md_info, df_out)
        members  = re.findall(r'/dev/(?!md)\S+', md_info)
        non_raid = filter_devs(non_raid, members)

        member_states = get_member_states(md_info)
        disk_list     = get_disks_from_lsblk(lsblk_map, members) if members else []
        sys_dir       = get_md_sysfs_dir(md)

        enriched_disks = []
        for d in disk_list:
            smart     = smart_cache.get(d['dev']) or get_smart_info(d['dev'])
            state_txt = member_states.get(d['dev'], '')
            dev_base  = os.path.basename(d['dev'])
            part_name = next((os.path.basename(m) for m in members if os.path.basename(m).startswith(dev_base)), dev_base)
            slot_raw  = read_sysfs(f'{sys_dir}/dev-{part_name}/slot', '-')
            err_raw   = read_sysfs(f'{sys_dir}/dev-{part_name}/errors', '0')
            st_sysfs  = read_sysfs(f'{sys_dir}/dev-{part_name}/state', '')

            enriched_disks.append({
                **d,
                'smart':      smart,
                'state_txt':  state_txt,
                'raid_md':    md,
                'member_dev': f'/dev/{part_name}',
                'slot':       slot_raw,
                'md_errors':  err_raw,
                'md_state':   st_sysfs,
                'lsblk':      lsblk_map.get(d['dev'], {}),
            })

        r_sum['disks'] = enriched_disks
        raid_list.append(r_sum)

    # Step 4: Build standalone (non-RAID) disk records and finalize snapshot.
    standalone_disks = []
    if non_raid:
        for d in get_disks_from_lsblk(lsblk_map, non_raid):
            smart = smart_cache.get(d['dev']) or get_smart_info(d['dev'])
            standalone_disks.append({
                **d,
                'smart':      smart,
                'state_txt':  '',
                'raid_md':    None,
                'member_dev': d['dev'],
                'slot':       '-',
                'md_errors':  '0',
                'md_state':   '',
                'lsblk':      lsblk_map.get(d['dev'], {}),
            })

    if on_progress:
        on_progress(pct=100, detail='ready')

    return {
        'raids':      raid_list,
        'standalone': standalone_disks,
        'df_out':     df_out,
        'updated_at': datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


def refresh_raid_fast(telemetry):
    """
    Input:
      - Parameters:
          * telemetry (dict): Existing telemetry bundle returned by
            collect_full_telemetry() (mutated in place).
      - External Sources:
          * Files (read-only): /sys/block/<mdX>/md/* and /proc/mdstat via
            parse_raid_summary(); optional fallback 'df -hPT' if df_out is empty.
          * Local wall-clock via datetime.now().

    Objective:
      Refresh live MDADM sync/scrub progress, speed, mismatch counts, and ETA
      for all arrays every 2 seconds without invoking slow smartctl queries or
      waking spun-down drives, preserving existing enriched member disk lists.

    Output:
      - Return (None): Updates telemetry['raids'] and telemetry['updated_at']
        in place.
      - Side Effects: Mutates telemetry dict in place; performs read-only
        sysfs and /proc/mdstat reads.

    Example Output:
      None  # telemetry['updated_at'] becomes '2026-12-19 02:15:02'
    """
    df_out = telemetry.get('df_out') or run('df -hPT 2>/dev/null')
    for i, r in enumerate(telemetry['raids']):
        md      = r['md']
        md_info = r['md_info']
        updated = parse_raid_summary(md, md_info, df_out)
        updated['disks'] = r['disks']
        telemetry['raids'][i] = updated
    telemetry['updated_at'] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def find_disk_obj(telemetry, dev_id):
    """
    Input:
      - Parameters:
          * telemetry (dict): Full telemetry bundle from collect_full_telemetry().
          * dev_id (str): Whole-disk device path to look up (e.g. '/dev/sda').
      - External Sources: None.

    Objective:
      Search both RAID member disk lists and the standalone disk list for the
      enriched disk dictionary whose 'dev' key equals dev_id.

    Output:
      - Return (dict | None): Matching disk dict, or None if not found.
      - Side Effects: None (pure lookup).

    Example Output:
      {'dev': '/dev/sda', 'model': 'WDC WD120EMFZ', 'smart': {...}, ...}
      None
    """
    for r in telemetry['raids']:
        for d in r['disks']:
            if d['dev'] == dev_id:
                return d
    for d in telemetry['standalone']:
        if d['dev'] == dev_id:
            return d
    return None


def find_raid_obj(telemetry, md_id):
    """
    Input:
      - Parameters:
          * telemetry (dict): Full telemetry bundle from collect_full_telemetry().
          * md_id (str): MD array device path to look up (e.g. '/dev/md0').
      - External Sources: None.

    Objective:
      Locate the RAID summary dictionary inside telemetry['raids'] whose 'md'
      key matches md_id.

    Output:
      - Return (dict | None): Matching RAID dict, or None if not found.
      - Side Effects: None (pure lookup).

    Example Output:
      {'md': '/dev/md0', 'level': 'raid6', 'disks': [...], ...}
      None
    """
    for r in telemetry['raids']:
        if r['md'] == md_id:
            return r
    return None


################################################################################
# duf-Style Table Layout & Formatting Engine
################################################################################

def fmt_model(d):
    """
    Input:
      - Parameters:
          * d (dict): Enriched disk dictionary containing 'model' (str).
      - External Sources: None.

    Objective:
      Format a drive model string for compact table display, truncating models
      longer than 24 characters to 22 characters plus '..'.

    Output:
      - Return (str): Display-ready model string (at most 24 characters).
      - Side Effects: None (pure function).

    Example Output:
      'WDC WD120EMFZ-11A6JA0'
      'Samsung SSD 990 PRO wi..'
    """
    m = d['model']
    return (m[:22] + '..') if len(m) > 24 else m


def fmt_serial(d):
    """
    Input:
      - Parameters:
          * d (dict): Enriched disk dictionary containing d['smart']['serial'].
      - External Sources: None.

    Objective:
      Abbreviate long drive serial numbers to '..' plus their last 6 characters
      for tight table alignment while preserving short or 'UNK' serials intact.

    Output:
      - Return (str): Compact serial string (at most 8 characters).
      - Side Effects: None (pure function).

    Example Output:
      '..G49A1T'
      'UNK'
    """
    s = d['smart']['serial']
    return ('..' + s[-6:]) if len(s) > 6 else s


def fmt_poh(d):
    """
    Input:
      - Parameters:
          * d (dict): Enriched disk dictionary containing d['smart']['poh'] (int).
      - External Sources: None.

    Objective:
      Format drive Power-On Hours compactly as '0h', '<N>h' below 1,000 hours,
      or '<X.Y>k' for 1,000+ hours.

    Output:
      - Return (str): Compact POH string.
      - Side Effects: None (pure function).

    Example Output:
      '32.1k'
      '480h'
      '0h'
    """
    poh = d['smart']['poh']
    if not poh:
        return '0h'
    if poh >= 1000:
        return f'{poh / 1000:.1f}k'
    return f'{poh}h'


def fmt_temp(d):
    """
    Input:
      - Parameters:
          * d (dict): Enriched disk dictionary containing d['smart']['temp'] (int).
      - External Sources: None.

    Objective:
      Format the drive thermal sensor reading as '<N>°C' when positive, or
      'N/A' when unavailable or zero.

    Output:
      - Return (str): Temperature string or 'N/A'.
      - Side Effects: None (pure function).

    Example Output:
      '34°C'
      'N/A'
    """
    t = d['smart']['temp']
    return f'{t}°C' if t > 0 else 'N/A'


def fmt_errs(d):
    """
    Input:
      - Parameters:
          * d (dict): Enriched disk dictionary containing d['smart'] keys
            'pend', 'uncorr', and 'realloc'.
      - External Sources: None.

    Objective:
      Summarize non-zero critical SMART sector error counters into compact
      tagged tokens ('P:<pend>', 'U:<uncorr>', 'R:<realloc>') separated by
      spaces, returning '0' when all three counters are zero.

    Output:
      - Return (str): Compact error summary string or '0'.
      - Side Effects: None (pure function).

    Example Output:
      '0'
      'P:2 U:1 R:4'
    """
    smart = d['smart']
    errs = []
    if smart['pend']:    errs.append(f'P:{smart["pend"]}')
    if smart['uncorr']:  errs.append(f'U:{smart["uncorr"]}')
    if smart['realloc']: errs.append(f'R:{smart["realloc"]}')
    return ' '.join(errs) if errs else '0'


def fmt_disk_mounts(d):
    """
    Input:
      - Parameters:
          * d (dict): Enriched disk dictionary containing optional nested
            'lsblk' blockdevice tree.
      - External Sources: None.

    Objective:
      Walk the disk's lsblk mountpoint plus two levels of children (partitions
      and nested LVM/dm volumes), deduplicate mountpoints in discovery order,
      join with ', ', and truncate past 20 characters with '..'. Returns '-'
      when no mountpoints are found.

    Output:
      - Return (str): Comma-separated mountpoint string (max 20 chars) or '-'.
      - Side Effects: None (pure function).

    Example Output:
      '/, /boot/efi'
      '/mnt/backup, /var/..'
      '-'
    """
    lsblk = d.get('lsblk', {})
    mps = []
    if lsblk.get('mountpoint'):
        mps.append(lsblk['mountpoint'])
    for ch in lsblk.get('children', []):
        mp = ch.get('mountpoint')
        if mp:
            mps.append(mp)
        for sub in ch.get('children', []):
            if sub.get('mountpoint'):
                mps.append(sub['mountpoint'])
    if mps:
        seen = []
        for m in mps:
            if m not in seen:
                seen.append(m)
        res = ', '.join(seen)
        return (res[:18] + '..') if len(res) > 20 else res
    return '-'


def fmt_state(d):
    """
    Input:
      - Parameters:
          * d (dict): Enriched disk dictionary with 'raid_md', 'state_txt',
            'md_state', and 'lsblk'.
      - External Sources: None.

    Objective:
      Resolve the rightmost table column text for a disk: return its MDADM
      member state ('active sync', 'spare', etc.) for RAID members, or its
      mounted filesystem path(s) via fmt_disk_mounts() for standalone disks.

    Output:
      - Return (str): Member state string or mountpoint summary.
      - Side Effects: None (pure function).

    Example Output:
      'active sync'
      '/, /boot/efi'
    """
    if d['raid_md']:
        st = d['state_txt'] or d['md_state'] or 'unknown'
        return st
    return fmt_disk_mounts(d)


def build_raid_cells(r, selected=False, expanded=False):
    """
    Input:
      - Parameters:
          * r (dict): RAID summary dictionary returned by parse_raid_summary().
          * selected (bool): Prefix array name with '❯ ' highlight glyph when
            True (default False).
          * expanded (bool): Prefix array name with '▾ ' expanded glyph when
            True (default False; takes precedence over selected).
      - External Sources:
          * Module ANSI color constants CYAN, BOLD, BLUE, WHITE, MAGENTA,
            GREEN, GRAY, RESET.

    Objective:
      Format the 8 ANSI-styled column cells matching layout['raid_headers']
      (ARRAY, MOUNTED ON, LEVEL, SIZE, USED, AVAIL, USE%, STATE) for a single
      MDADM array row.

    Output:
      - Return (list[str]): 8-element list of ANSI-formatted cell strings.
      - Side Effects: None (pure function).

    Example Output:
      ['/dev/md0', '/mnt/shin6', 'raid6', '44T', '28T', '14T', '[#######...]   67%', '● ACTIVE (6/6)']
    """
    df = r['df']
    size_val  = df['total'] if df['total'] != '-' else r['size']
    used_val  = df['used']
    avail_val = df['avail']
    pct_val   = df['pct']

    if df['mount_pt'] != '-':
        use_cell = f'{usage_bar(pct_val, 10)} {pct_val:>4.0f}%'
    else:
        use_cell = f'{GRAY}unmounted{RESET}'

    st_col = r['state_col']
    su     = r['su']
    dev_ratio = f"{r['active']}/{r['total']}"
    state_cell = f'{st_col}● {su}{RESET} {GRAY}({dev_ratio}){RESET}'

    if expanded:
        arr_col = f'{CYAN}{BOLD}▾ {r["md"]}{RESET}'
    elif selected:
        arr_col = f'{CYAN}{BOLD}❯ {r["md"]}{RESET}'
    else:
        arr_col = f'{BLUE}{BOLD}{r["md"]}{RESET}'

    mnt_col = f'{WHITE}{df["mount_pt"]}{RESET}' if df['mount_pt'] != '-' else f'{GRAY}-{RESET}'

    return [
        arr_col,
        mnt_col,
        f'{MAGENTA}{r["level"]}{RESET}',
        f'{WHITE}{size_val}{RESET}',
        f'{WHITE}{used_val}{RESET}',
        f'{GREEN}{avail_val}{RESET}' if avail_val != '-' else f'{GRAY}-{RESET}',
        use_cell,
        state_cell,
    ]


def build_disk_cells(d, selected=False, expanded=False):
    """
    Input:
      - Parameters:
          * d (dict): Enriched disk dictionary (RAID member or standalone).
          * selected (bool): Prefix device path with '❯ ' when True (default False).
          * expanded (bool): Prefix device path with '▾ ' when True (default
            False; takes precedence over selected).
      - External Sources:
          * Module ANSI color constants RED, YELLOW, GREEN, BLUE, CYAN, WHITE,
            GRAY, BOLD, RESET.

    Objective:
      Format the 9 ANSI-styled column cells matching disk table headers
      (DEVICE, MODEL, SERIAL, SIZE, TYPE, POH, TEMP, ERRORS, STATE/MOUNTED ON),
      applying health-threshold colors (POH >50k RED / >30k YELLOW; Temp >=50C
      RED / >=40C YELLOW; any sector error RED) and escalating the model color
      to RED when any critical metric triggers RED.

    Output:
      - Return (list[str]): 9-element list of ANSI-formatted cell strings.
      - Side Effects: None (pure function).

    Example Output:
      ['/dev/sda', 'WDC WD120EMFZ-11A6JA0', '..G49A1T', '10.9T', 'HDD', '32.1k', '34°C', '0', '● active sync']
    """
    # Step 1: Compute threshold colors for POH, temperature, errors, and media type.
    smart      = d['smart']
    model      = fmt_model(d)
    serial_fmt = fmt_serial(d)
    poh        = smart['poh']
    poh_col    = RED if poh > 50000 else YELLOW if poh > 30000 else GREEN if poh else GRAY
    poh_fmt    = fmt_poh(d)

    temp       = smart['temp']
    temp_col   = RED if temp >= 50 else YELLOW if temp >= 40 else GREEN if temp > 0 else GRAY
    temp_out   = fmt_temp(d)

    err_str    = fmt_errs(d)
    err_col    = RED if err_str != '0' else GREEN

    type_col   = CYAN if d['type'] in ('SSD', 'NVMe') else YELLOW

    # Step 2: Format RAID member state badge or standalone mountpoint cell.
    state_txt  = fmt_state(d)
    if d['raid_md']:
        if   re.search(r'faulty|fail',           state_txt): state_col, badge = RED,    '✖ '
        elif re.search(r'spare',                  state_txt): state_col, badge = BLUE,   '◌ '
        elif re.search(r'rebuild|recover|resync', state_txt): state_col, badge = YELLOW, '↻ '
        else:                                                 state_col, badge = GREEN,  '● '
        state_cell = f'{state_col}{badge}{state_txt}{RESET}'
    else:
        state_col  = WHITE if state_txt != '-' else GRAY
        state_cell = f'{state_col}{state_txt}{RESET}'

    # Step 3: Highlight device selector prefix and assemble the 9-cell row list.
    model_col = RED if RED in (poh_col, temp_col, err_col) else WHITE
    dev_str   = d['dev']
    if expanded:
        dev_cell = f'{CYAN}{BOLD}▾ {dev_str}{RESET}'
    elif selected:
        dev_cell = f'{CYAN}{BOLD}❯ {dev_str}{RESET}'
    else:
        dev_cell = f'{CYAN}{dev_str}{RESET}'

    return [
        dev_cell,
        f'{model_col}{model}{RESET}',
        f'{GRAY}{serial_fmt}{RESET}',
        f'{WHITE}{d["size"]}{RESET}',
        f'{type_col}{d["type"]}{RESET}',
        f'{poh_col}{poh_fmt}{RESET}',
        f'{temp_col}{temp_out}{RESET}',
        f'{err_col}{err_str}{RESET}',
        state_cell,
    ]


def compute_layout(telemetry):
    """
    Input:
      - Parameters:
          * telemetry (dict): Full telemetry bundle containing 'raids' and
            'standalone' lists.
      - External Sources: None.

    Objective:
      Compute synchronized duf-style column widths across the 8-column RAID
      header table and 9-column Disk table so every card shares an identical
      outer right edge, aligned first column ('ARRAY'/'DEVICE'), and minimum
      inner width of 88 columns.
      Processing rules:
        1. Measure maximum visible widths across all RAID rows (with selection
           prefix reserved) and all member + standalone disk rows.
        2. Lock column 0 width to max(raid_widths[0], disk_widths[0]).
        3. Compute target_inner = max(r_inner, d_inner, 88) and distribute any
           horizontal slack to column 1 (if narrower than its counterpart) and
           then to the final column so both grids sum to exact target_inner.
        4. Return headers, alignments, widths, inner_w, outer_w, and row_w.

    Output:
      - Return (dict): Layout geometry dictionary with 10 keys:
          * raid_headers, raid_aligns, raid_widths, disk_headers_raid,
            disk_headers_stnd, disk_aligns, disk_widths, inner_w, outer_w,
            row_w.
      - Side Effects: None (pure function).

    Example Output:
      {
          'raid_headers': ['ARRAY', 'MOUNTED ON', 'LEVEL', 'SIZE', 'USED', 'AVAIL', 'USE%', 'STATE'],
          'raid_widths': [12, 22, 5, 5, 4, 5, 18, 22],
          'disk_widths': [12, 22, 8, 5, 4, 5, 4, 6, 13],
          'inner_w': 106,
          'outer_w': 108,
          'row_w': 110,
          ...
      }
    """
    # Step 1: Measure worst-case visible column widths across all RAID arrays.
    raid_headers = ['ARRAY', 'MOUNTED ON', 'LEVEL', 'SIZE', 'USED', 'AVAIL', 'USE%', 'STATE']
    raid_aligns  = ['left',  'left',       'left',  'right', 'right', 'right', 'left', 'left']
    raid_widths  = [len(h) for h in raid_headers]

    for r in telemetry['raids']:
        cells = build_raid_cells(r, selected=True, expanded=True)
        for i, c in enumerate(cells):
            raid_widths[i] = max(raid_widths[i], vis_len(c))

    # Step 2: Measure worst-case visible column widths across all member & standalone disks.
    disk_headers_raid = ['DEVICE', 'MODEL', 'SERIAL', 'SIZE', 'TYPE', 'POH', 'TEMP', 'ERRORS', 'STATE']
    disk_headers_stnd = ['DEVICE', 'MODEL', 'SERIAL', 'SIZE', 'TYPE', 'POH', 'TEMP', 'ERRORS', 'MOUNTED ON']
    disk_aligns       = ['left',   'left',  'left',   'right', 'left', 'right', 'right', 'right', 'left']
    disk_widths       = [max(len(h1), len(h2)) for h1, h2 in zip(disk_headers_raid, disk_headers_stnd)]

    all_disks = [d for r in telemetry['raids'] for d in r['disks']] + list(telemetry['standalone'])
    for d in all_disks:
        cells = build_disk_cells(d, selected=True, expanded=True)
        for i, c in enumerate(cells):
            disk_widths[i] = max(disk_widths[i], vis_len(c))

    # Step 3: Align column 0 and equalize total inner width across both grids.
    def total_inner(w_list):
        """Input: w_list (list[int]) -> Objective: Compute total inner width including cell padding and vertical bars -> Output: int."""
        return sum(w_list) + 2 * len(w_list) + max(0, len(w_list) - 1)

    col0 = max(raid_widths[0], disk_widths[0])
    raid_widths[0] = col0
    disk_widths[0] = col0

    r_inner = total_inner(raid_widths)
    d_inner = total_inner(disk_widths)
    target_inner = max(r_inner, d_inner, 88)

    if r_inner < target_inner:
        diff = target_inner - r_inner
        if raid_widths[1] < disk_widths[1] and (disk_widths[1] - raid_widths[1]) <= diff:
            c1_add = disk_widths[1] - raid_widths[1]
            raid_widths[1] += c1_add
            diff -= c1_add
        raid_widths[-1] += diff

    if d_inner < target_inner:
        diff = target_inner - d_inner
        if disk_widths[1] < raid_widths[1] and (raid_widths[1] - disk_widths[1]) <= diff:
            c1_add = raid_widths[1] - disk_widths[1]
            disk_widths[1] += c1_add
            diff -= c1_add
        disk_widths[-1] += diff

    # Step 4: Package synchronized geometry metrics for all card renderers.
    outer_w = target_inner + 2

    return {
        'raid_headers':      raid_headers,
        'raid_aligns':       raid_aligns,
        'raid_widths':       raid_widths,
        'disk_headers_raid': disk_headers_raid,
        'disk_headers_stnd': disk_headers_stnd,
        'disk_aligns':       disk_aligns,
        'disk_widths':       disk_widths,
        'inner_w':           target_inner,
        'outer_w':           outer_w,
        'row_w':             outer_w + 2,
    }


################################################################################
# Progressive Drill-Down Catalogs (RAID & Drive Actions + Deep Attribute Explanations)
################################################################################

SMART_ATTR_CATALOG = {
    1:   (
        'Raw Read Error Rate',
        'GREEN',
        'Rate of hardware read errors from the disk surface before ECC correction. Note: Seagate/WDC enterprise drives normalise this internally; raw 0 is ideal.',
        'Non-zero or rapidly climbing raw values on WDC/HGST drives can indicate head degradation or media surface wear.',
    ),
    2:   (
        'Throughput Performance',
        'GREEN',
        'Overall internal throughput efficiency of the drive measured during offline operations.',
        'Degradation below threshold indicates mechanical or servo slowdown.',
    ),
    3:   (
        'Spin-Up Time',
        'GREEN',
        'Average time (in milliseconds) required for the spindle motor to accelerate platters from 0 RPM to full operating RPM.',
        'Increasing spin-up times point to spindle bearing wear or power delivery under-voltage.',
    ),
    4:   (
        'Start / Stop Count',
        'GREEN',
        'Total number of spindle motor start/stop cycles over the lifetime of the drive.',
        'High counts (>10,000) increase mechanical wear on spindle bearings and heads.',
    ),
    5:   (
        'Reallocated Sectors Count (CRITICAL)',
        'RED',
        'Count of bad sectors that failed read/write verification and were permanently remapped to spare reserve sectors.',
        'Any non-zero value means physical surface damage has occurred. If this number grows, replace the drive immediately.',
    ),
    7:   (
        'Seek Error Rate',
        'GREEN',
        'Rate of magnetic head positioning errors when seeking across tracks.',
        'Elevated seek errors indicate actuator arm, voice coil, or servo track issues.',
    ),
    8:   (
        'Seek Time Performance',
        'GREEN',
        'Efficiency of magnetic head seek operations during internal tests.',
        'Declining values suggest mechanical friction or actuator aging.',
    ),
    9:   (
        'Power-On Hours (POH)',
        'GREEN',
        'Total cumulative hours the drive has been powered on (8,760 hours = 1 continuous year).',
        'Enterprise HDDs are rated for ~43,800h (5 years) to 50,000h+ before preventative replacement is recommended.',
    ),
    10:  (
        'Spin Retry Count (CRITICAL)',
        'RED',
        'Number of retry attempts required to spin platters up to operating speed after the first attempt failed.',
        'Non-zero values indicate severe spindle motor, bearing, or 12V power rail problems.',
    ),
    12:  (
        'Power Cycle Count',
        'GREEN',
        'Total number of full power-on / power-off cycles experienced by the device.',
        'Normal metric; frequent cold power cycling causes thermal expansion/contraction stress.',
    ),
    22:  (
        'Helium Level',
        'GREEN',
        'Percentage (0–100%) of internal hermetically sealed helium atmosphere remaining inside a HelioSeal enterprise drive.',
        'Values below threshold (25) indicate seal leakage, which increases aerodynamic drag, heat, and head flying height errors.',
    ),
    187: (
        'Reported Uncorrectable Errors (CRITICAL)',
        'RED',
        'Number of read errors that could not be recovered by hardware Error-Correcting Code (ECC).',
        'Non-zero values mean unrecoverable read failures were returned to the host/RAID layer.',
    ),
    188: (
        'Command Timeout',
        'YELLOW',
        'Number of aborted operations due to HDD/SSD controller unresponsiveness or timeout.',
        'Often caused by loose SATA/SAS cables, backplane issues, or drive firmware stalls.',
    ),
    192: (
        'Power-Off Retract Count',
        'GREEN',
        'Number of times the heads were loaded onto the ramp during an unexpected power loss or emergency unload.',
        'High counts indicate frequent unclean shutdowns or power drops.',
    ),
    193: (
        'Load / Unload Cycle Count',
        'GREEN',
        'Number of times the read/write heads parked onto the unload ramp and loaded back onto the platters.',
        'Enterprise drives are typically rated for 300,000 to 600,000 load cycles.',
    ),
    194: (
        'Temperature Celsius',
        'GREEN',
        'Current internal temperature measured by the on-drive thermal sensor.',
        'Ideal operating range is 25°C–40°C. Sustained operation >45°C accelerates lubricant breakdown; >50°C is critical.',
    ),
    196: (
        'Reallocation Event Count (CRITICAL)',
        'RED',
        'Total number of attempts to transfer data from a bad sector to the spare sector pool (both successful and unsuccessful).',
        'Non-zero values confirm physical media degradation.',
    ),
    197: (
        'Current Pending Sector Count (CRITICAL)',
        'RED',
        'Number of unstable sectors waiting to be remapped on the next write or parity repair operation.',
        'CRITICAL: Unreadable sectors currently exist on the drive. A RAID parity scrub/repair will rewrite and clear or reallocate them.',
    ),
    198: (
        'Offline Uncorrectable Sector Count (CRITICAL)',
        'RED',
        'Total number of uncorrectable sectors discovered during offline surface scans.',
        'CRITICAL: Immediate indicator of failing media surface. Prepare replacement drive.',
    ),
    199: (
        'UDMA CRC Error Count',
        'YELLOW',
        'Number of interface cyclic redundancy check (CRC) errors detected during host-to-drive data transfer.',
        'Almost always caused by a degraded SATA/SAS cable, dirty backplane connector, or HBA port rather than the platters.',
    ),
    200: (
        'Multi-Zone Error Rate / Write Error Rate',
        'YELLOW',
        'Rate of errors found when writing a sector across multiple platter zones.',
        'Non-zero values can indicate recording head weakness.',
    ),
}


def get_disk_sub_items(d, show_raw_smart=False):
    """
    Input:
      - Parameters:
          * d (dict): Enriched disk dictionary containing d['smart']['attrs'].
          * show_raw_smart (bool): Toggles the '[d]' action label between
            'Show' and 'Hide' (default False).
      - External Sources: None.

    Objective:
      Build the ordered list of cursor-selectable items rendered in the L1
      Focused Drive Inspector: up to 12 key or non-zero SMART attributes
      followed by the 5 diagnostic/navigation disk actions (short test, long
      test, abort test, raw smartctl toggle, back).

    Output:
      - Return (list[tuple[str, str, Any]]): List of (sub_type, sub_key, payload)
        tuples where sub_type is 'smart_attr' (payload is attribute dict) or
        'disk_act' (payload is display label string).
      - Side Effects: None (pure function).

    Example Output:
      [
          ('smart_attr', 'attr_5', {'id': 5, 'name': 'Reallocated_Sector_Ct', ...}),
          ('disk_act', 'short_test', '[s] Start SMART Short Offline Self-Test (~2 min)'),
          ('disk_act', 'back', '[q] Back to Overview Table (Esc / ←)'),
      ]
    """
    items = []
    smart = d['smart']
    key_ids = {1, 2, 3, 4, 5, 7, 8, 9, 10, 12, 187, 188, 192, 193, 194, 196, 197, 198, 199, 200, 202, 231, 233}
    shown_attrs = [a for a in smart['attrs'] if a['id'] in key_ids or a['raw_int'] > 0][:12]
    for a in shown_attrs:
        items.append(('smart_attr', f"attr_{a['id']}", a))

    items.append(('disk_act', 'short_test', '[s] Start SMART Short Offline Self-Test (~2 min)'))
    items.append(('disk_act', 'long_test',  '[l] Start SMART Extended Surface Self-Test'))
    items.append(('disk_act', 'abort_test', '[x] Abort Running SMART Self-Test'))
    items.append(('disk_act', 'toggle_raw', f"[d] {'Hide' if show_raw_smart else 'Show'} Full smartctl --all Output"))
    items.append(('disk_act', 'back',       '[q] Back to Overview Table (Esc / ←)'))
    return items


def get_disk_item_meta(sub_type, sub_key, sub_obj, d):
    """
    Input:
      - Parameters:
          * sub_type (str): Either 'smart_attr' or 'disk_act'.
          * sub_key (str): Attribute key ('attr_<id>') or action slug
            ('short_test', 'long_test', 'abort_test', etc.).
          * sub_obj (dict | str): SMART attribute dict for 'smart_attr', or
            label string for 'disk_act'.
          * d (dict): Enriched disk dictionary containing 'dev' and 'size'.
      - External Sources:
          * Module constant SMART_ATTR_CATALOG and ANSI colors RED, YELLOW,
            GREEN, CYAN, RESET.

    Objective:
      Build the structured L2 Checkpoint / SMART Deep-Dive metadata dictionary
      explaining safety classification, exact smartctl target, operational
      purpose, and physical drive impact for a selected attribute or disk
      diagnostic action.
      Processing rules:
        1. For 'smart_attr': look up SMART_ATTR_CATALOG by attribute ID (or
           synthesize a generic vendor attribute explanation), classify risk
           as CRITICAL/ADVISORY/HEALTHY, and mark is_Executable=False.
        2. For 'disk_act': return the curated hardware-impact card for
           short_test, long_test, or abort_test (is_Executable=True), falling
           back to a zero-impact navigation card for unrecognized keys.

    Output:
      - Return (dict): Metadata dict with keys 'is_Executable' (bool),
        'title' (str), 'risk' (str), 'kernel' (str), 'info' (str), and
        'impact' (str).
      - Side Effects: None (pure function).

    Example Output:
      {
          'is_Executable': True,
          'title': 'Start SMART Short Offline Self-Test on /dev/sda',
          'risk': '■ SAFE — Non-Destructive ~2 Minute Captive/Offline Diagnostic',
          'kernel': 'smartctl -t short /dev/sda',
          'info': 'Instructs the drive firmware to run its internal Short Offline Self-Test: ...',
          'impact': 'Runs entirely inside the drive controller in the background (~1-2 minutes)...',
      }
    """
    # Step 1: Build read-only L2 deep-dive metadata for a SMART attribute row.
    dev = d['dev']
    if sub_type == 'smart_attr':
        a = sub_obj
        aid = a['id']
        cat = SMART_ATTR_CATALOG.get(aid)
        if cat:
            title_desc, sev, info_txt, impact_txt = cat
        else:
            title_desc = a['name'].replace('_', ' ')
            sev = 'RED' if a['raw_int'] > 0 and aid in (5, 187, 188, 196, 197, 198, 199) else 'GREEN'
            info_txt = f"Vendor SMART attribute #{aid} ({a['name']}). Current normalized value={a['value']}, worst={a['worst']}, threshold={a['thresh']}."
            impact_txt = f"Current raw telemetry counter is '{a['raw']}'. Monitor for sudden changes toward threshold ({a['thresh']})."

        is_bad = (aid in (5, 10, 187, 196, 197, 198) and a['raw_int'] > 0)
        risk_col = RED if is_bad else (YELLOW if sev == 'YELLOW' and a['raw_int'] > 0 else GREEN)
        risk_lbl = 'CRITICAL ANOMALY DETECTED' if is_bad else ('HEALTHY — Within Normal Spec' if risk_col == GREEN else 'ADVISORY METRIC')

        return {
            'is_Executable': False,
            'title':  f"SMART Attribute #{aid}: {a['name']} ({dev})",
            'risk':   f"{risk_col}■ {risk_lbl} · Value: {a['value']} (Worst: {a['worst']}, Thresh: {a['thresh']}) · Raw: {a['raw']}{RESET}",
            'kernel': f"smartctl --all {dev} (ATA/SMART Attribute ID {aid})",
            'info':   info_txt,
            'impact': impact_txt,
        }

    # Step 2: Look up executable hardware-checkpoint metadata for disk self-test actions.
    catalog = {
        'short_test': {
            'is_Executable': True,
            'title':  f'Start SMART Short Offline Self-Test on {dev}',
            'risk':   f'{GREEN}■ SAFE — Non-Destructive ~2 Minute Captive/Offline Diagnostic{RESET}',
            'kernel': f'smartctl -t short {dev}',
            'info':   (
                'Instructs the drive firmware to run its internal Short Offline Self-Test: checks '
                'electrical/mechanical performance, read/verify of a small sample of sectors, and headservo.'
            ),
            'impact': (
                'Runs entirely inside the drive controller in the background (~1-2 minutes) with '
                'negligible impact on normal filesystem or RAID I/O.'
            ),
        },
        'long_test': {
            'is_Executable': True,
            'title':  f'Start SMART Extended Surface Self-Test on {dev}',
            'risk':   f'{YELLOW}■ SAFE FOR DATA (Read-Only) — Full Platter Surface Verification{RESET}',
            'kernel': f'smartctl -t long {dev}',
            'info':   (
                'Runs an exhaustive read-verify scan across 100% of the drive surface inside drive '
                'firmware to locate any weak or unreadable sectors.'
            ),
            'impact': (
                f'Takes several hours on large HDDs ({d["size"]}). Automatically yields to host I/O, '
                'but keeps the drive spinning and warm until completion.'
            ),
        },
        'abort_test': {
            'is_Executable': True,
            'title':  f'Abort Running SMART Self-Test on {dev}',
            'risk':   f'{GREEN}■ SAFE — Immediately Cancels Background SMART Test{RESET}',
            'kernel': f'smartctl -X {dev}',
            'info':   'Sends the SMART Offline Immediate Abort command to halt any active self-test.',
            'impact': 'Zero data impact; immediately stops background self-test head activity.',
        },
    }
    return catalog.get(sub_key, {
        'is_Executable': False,
        'title':  f'Drive Inspector ({dev})',
        'risk':   f'{CYAN}■ ZERO HARDWARE IMPACT{RESET}',
        'kernel': 'None',
        'info':   'Navigation action.',
        'impact': 'Zero disk I/O.',
    })


def build_raid_menu_options(r, show_raw_detail=False):
    """
    Input:
      - Parameters:
          * r (dict): RAID summary dictionary containing r['sync_tel'].
          * show_raw_detail (bool): Toggles the '[d]' option label between
            'Show' and 'Hide' (default False).
      - External Sources:
          * Module ANSI color constants GRAY, RESET.

    Objective:
      Construct the context-sensitive ordered list of L1 RAID control menu
      options reflecting the array's live sync_action and pause bookmark
      (dimming inactive pause/resume choices and inserting '[x] Stop & Reset'
      only when a scrub is running or paused).

    Output:
      - Return (list[tuple[str, str]]): List of (action_key, display_label)
        tuples.
      - Side Effects: None (pure function).

    Example Output:
      [
          ('pause', '[p] Pause Check (currently idle)'),
          ('resume', '[r] Start / Resume Check'),
          ('full_check', '[f] Start Full Check from 0.0% (reset saved progress)'),
          ('repair', '[m] Start Parity Repair Scrub (repair mismatches)'),
          ('spd_quiet', '[1] Speed Profile: Quiet / Background (max 50 MB/s)'),
          ('spd_normal', '[2] Speed Profile: System Default (max 200 MB/s)'),
          ('spd_turbo', '[3] Speed Profile: Turbo / Unthrottled (max 1,000 MB/s)'),
          ('toggle_raw', '[d] Show Full mdadm --detail Output'),
          ('back', '[q] Back to Overview Table (Esc / ←)'),
      ]
    """
    tel       = r['sync_tel']
    action    = tel['sync_action']
    is_paused = tel['is_paused']
    pct       = tel['pct']

    opts = []
    if action in ('check', 'repair', 'resync'):
        opts.append(('pause', f"[p] Pause {action.upper()} (save progress at {pct:.1f}% / sector {tel['cur_sectors']:,})"))
    else:
        opts.append(('pause', f"{GRAY}[p] Pause Check (currently idle){RESET}"))

    if is_paused:
        opts.append(('resume', f"[r] Resume Check from {pct:.1f}% (sector {tel['sync_min']:,})"))
    elif action == 'idle':
        opts.append(('resume', "[r] Start / Resume Check"))
    else:
        opts.append(('resume', f"{GRAY}[r] Resume Check (already running){RESET}"))

    opts.append(('full_check', "[f] Start Full Check from 0.0% (reset saved progress)"))

    if is_paused or action != 'idle':
        opts.append(('stop_reset', "[x] Stop & Reset Check (set idle & clear saved sector)"))

    opts.append(('repair',     "[m] Start Parity Repair Scrub (repair mismatches)"))
    opts.append(('spd_quiet',  "[1] Speed Profile: Quiet / Background (max 50 MB/s)"))
    opts.append(('spd_normal', "[2] Speed Profile: System Default (max 200 MB/s)"))
    opts.append(('spd_turbo',  "[3] Speed Profile: Turbo / Unthrottled (max 1,000 MB/s)"))
    opts.append(('toggle_raw', f"[d] {'Hide' if show_raw_detail else 'Show'} Full mdadm --detail Output"))
    opts.append(('back',       "[q] Back to Overview Table (Esc / ←)"))
    return opts


def get_raid_action_info(act_key, r):
    """
    Input:
      - Parameters:
          * act_key (str): RAID action key ('pause', 'resume', 'full_check',
            'stop_reset', 'repair', 'spd_quiet', 'spd_normal', 'spd_turbo', or
            navigation fallback).
          * r (dict): RAID summary dictionary providing 'md', 'total', 'size',
            and 'dev_size'.
      - External Sources:
          * Module ANSI color constants GREEN, YELLOW, CYAN, RESET.

    Objective:
      Return the structured L2 Hardware Checkpoint metadata dictionary for a
      RAID control command so operators can inspect its exact /sys/block/mdX/md/
      writes, safety classification, and thermal/mechanical disk impact before
      confirming execution.

    Output:
      - Return (dict): Metadata dict with keys 'is_Executable' (bool),
        'title' (str), 'risk' (str), 'kernel' (str), 'info' (str), and
        'impact' (str).
      - Side Effects: None (pure function).

    Example Output:
      {
          'is_Executable': True,
          'title': 'Pause Active Parity Check / Scrub',
          'risk': '■ SAFE — Non-Destructive · Drops Drive I/O to Zero',
          'kernel': '/sys/block/md0/md/{sync_action="idle", sync_min=<cur_sector>}',
          'info': 'Gracefully halts the running parity scrub and bookmarks...',
          'impact': 'Immediately drops sequential scrub read I/O across all 6 drives to zero...',
      }
    """
    # Step 1: Derive array-specific sysfs path and size strings for copy interpolation.
    md_short = os.path.basename(r['md'])
    sys_path = f'/sys/block/{md_short}/md'
    total_d  = r['total']
    size_str = r['size']
    dev_sz   = r['dev_size']

    # Step 2: Populate safety, kernel target, info, and hardware impact catalog.
    catalog = {
        'pause': {
            'is_Executable': True,
            'title':  'Pause Active Parity Check / Scrub',
            'risk':   f'{GREEN}■ SAFE — Non-Destructive · Drops Drive I/O to Zero{RESET}',
            'kernel': f'{sys_path}/{{sync_action="idle", sync_min=<cur_sector>}}',
            'info':   (
                'Gracefully halts the running parity scrub and bookmarks the exact 512-byte '
                'sector offset in kernel RAM (sync_min). Zero array data or parity is modified.'
            ),
            'impact': (
                f'Immediately drops sequential scrub read I/O across all {total_d} drives to zero. '
                'Drive heads unload from continuous sweep, disk temperatures drop by ~2-5°C, '
                'and 100% of I/O bandwidth is returned to user applications. (Bookmark resets on reboot.)'
            ),
        },
        'resume': {
            'is_Executable': True,
            'title':  'Start / Resume Read-Only Parity Check',
            'risk':   f'{GREEN}■ SAFE — 100% Read-Only Verification (Zero Disk Writes){RESET}',
            'kernel': f'{sys_path}/{{sync_max="max", sync_action="check"}}',
            'info':   (
                'Instructs the Linux MD driver to read all data and parity stripes starting from '
                'the saved sync_min sector offset and verify RAID parity math. Only increments '
                'mismatch_cnt if a discrepancy is found; never overwrites data or parity.'
            ),
            'impact': (
                f'Generates sustained sequential read I/O across all {total_d} member drives at the '
                'active speed limit. Increases HDD head actuator duty, power draw, and drive temps '
                '(+2-6°C), with minor latency on concurrent random I/O. Zero write wear.'
            ),
        },
        'full_check': {
            'is_Executable': True,
            'title':  'Start Full Parity Check from 0.0%',
            'risk':   f'{YELLOW}■ SAFE FOR DATA (Read-Only) — Full-Surface Mechanical Read Sweep{RESET}',
            'kernel': f'{sys_path}/{{sync_min="0", sync_max="max", sync_action="check"}}',
            'info':   (
                'Discards any saved sync_min bookmark and starts a complete read-only parity '
                f'verification across 100% of the {size_str} array from sector 0. Protected by '
                'a [y/N] confirmation prompt when progress > 0%.'
            ),
            'impact': (
                f'Reads every sector of all {total_d} drives ({dev_sz} per drive). At 200 MB/s, '
                'this is a ~25-30h continuous sequential read sweep. 100% non-destructive to data, '
                'but puts all drives through a full-surface read workload.'
            ),
        },
        'stop_reset': {
            'is_Executable': True,
            'title':  'Stop Check & Reset Saved Sector Bookmark',
            'risk':   f'{GREEN}■ SAFE — Non-Destructive · Clears Saved Scrub Position{RESET}',
            'kernel': f'{sys_path}/{{sync_action="idle", sync_min="0", sync_max="max"}}',
            'info':   (
                'Immediately stops any running check/scrub and resets the saved sync_min sector '
                'offset back to 0 so the next check starts from the beginning of the array.'
            ),
            'impact': (
                'Halts background array I/O immediately and relieves drive thermal/mechanical load. '
                'Does not modify user data or RAID superblocks; only clears the progress bookmark.'
            ),
        },
        'repair': {
            'is_Executable': True,
            'title':  'Start Parity Repair Scrub (Rewrites Mismatched Parity)',
            'risk':   f'{YELLOW}■ CAUTION — Writes to Disk if Parity Mismatches Exist{RESET}',
            'kernel': f'{sys_path}/{{sync_action="repair"}} (Confirmation Required)',
            'info':   (
                'Reads all stripes like "check", but if any stripe has a parity mismatch, '
                'recalculates parity from the data blocks and WRITES the new parity block to disk.'
            ),
            'impact': (
                'Sustained sequential reads across all drives plus disk writes on mismatched stripes. '
                'Only use when Mismatches > 0 after verifying SMART health on all drives—running '
                'repair with a silently failing drive could overwrite valid parity.'
            ),
        },
        'spd_quiet': {
            'is_Executable': True,
            'title':  'Speed Profile: Quiet / Background (Max 50 MB/s)',
            'risk':   f'{GREEN}■ SAFE — Lowers Thermal & Mechanical Drive Stress{RESET}',
            'kernel': f'{sys_path}/{{sync_speed_min="1000", sync_speed_max="50000"}} KB/s',
            'info':   (
                'Caps MD background scrub/sync throughput at 50 MB/s per drive (with a 1 MB/s '
                'minimum floor when applications are actively reading/writing).'
            ),
            'impact': (
                'Minimizes HDD head contention, acoustics, power draw, and heat during daytime or '
                'production workloads, keeping filesystem latency low. Extends total scrub duration.'
            ),
        },
        'spd_normal': {
            'is_Executable': True,
            'title':  'Speed Profile: System Default (Max 200 MB/s)',
            'risk':   f'{GREEN}■ SAFE — Standard Linux MDADM Balanced Throttle{RESET}',
            'kernel': f'{sys_path}/{{sync_speed_min="1000", sync_speed_max="200000"}} KB/s',
            'info':   (
                'Restores the standard Linux kernel scrub ceiling of 200 MB/s per drive and '
                'automatically yields bandwidth whenever normal filesystem I/O is active.'
            ),
            'impact': (
                'Balanced sequential read rate matched to 7200 RPM enterprise HDDs (~200-260 MB/s). '
                'Moderate drive temperature rise (+3-5°C) while scrubbing; yields to user I/O.'
            ),
        },
        'spd_turbo': {
            'is_Executable': True,
            'title':  'Speed Profile: Turbo / Unthrottled (Max 1,000 MB/s)',
            'risk':   f'{YELLOW}■ MODERATE — Maximum Mechanical & Thermal Drive Load{RESET}',
            'kernel': f'{sys_path}/{{sync_speed_min="200000", sync_speed_max="1000000"}} KB/s',
            'info':   (
                'Raises the minimum guaranteed scrub floor to 200 MB/s and ceiling to 1,000 MB/s, '
                'forcing drives to scrub at full physical speed even during application I/O.'
            ),
            'impact': (
                f'Saturates sequential HDD bandwidth (~240-270 MB/s per drive across all {total_d} '
                'disks). Finishes scrubs in the shortest time, but maximizes drive temperatures, '
                'power draw, and application I/O latency.'
            ),
        },
    }

    # Step 3: Return matched catalog entry or zero-impact navigation fallback.
    return catalog.get(act_key, {
        'is_Executable': False,
        'title':  'Back to Overview',
        'risk':   f'{CYAN}■ ZERO HARDWARE IMPACT{RESET}',
        'kernel': 'None',
        'info':   'Navigation action.',
        'impact': 'Zero disk I/O.',
    })


def execute_raid_action(act_key, md):
    """
    Input:
      - Parameters:
          * act_key (str): Confirmed RAID action key from L2 checkpoint
            ('pause', 'resume', 'full_check', 'stop_reset', 'repair',
            'spd_quiet', 'spd_normal', 'spd_turbo').
          * md (str): Target MD array device path (e.g. '/dev/md0').
      - External Sources:
          * Indirect kernel sysfs writes via action_*() handlers.

    Objective:
      Dispatch an operator-approved L2 RAID action key to the corresponding
      sysfs action handler and return its (ok, status_msg) outcome tuple, or
      (False, '<md>: Unknown action.') for any unrecognized key.

    Output:
      - Return (tuple[bool, str]): (success, human-readable status message).
      - Side Effects: Writes kernel MD sysfs knobs under /sys/block/<mdX>/md/
        for recognized action keys.

    Example Output:
      (True, '/dev/md0: Set scrub speed profile to Quiet (50 MB/s max) (1,000 – 50,000 KB/s).')
      (False, '/dev/md0: Unknown action.')
    """
    if act_key == 'pause':
        return action_pause_check(md)
    elif act_key == 'resume':
        return action_resume_check(md)
    elif act_key == 'full_check':
        return action_start_full_check(md)
    elif act_key == 'stop_reset':
        return action_stop_reset_check(md)
    elif act_key == 'repair':
        return action_start_repair(md)
    elif act_key == 'spd_quiet':
        return action_set_speed(md, 1000, 50000, 'Quiet (50 MB/s max)')
    elif act_key == 'spd_normal':
        return action_set_speed(md, 1000, 200000, 'System Default (200 MB/s max)')
    elif act_key == 'spd_turbo':
        return action_set_speed(md, 200000, 1000000, 'Turbo (1,000 MB/s max)')
    return False, f"{md}: Unknown action."


def execute_disk_action(act_key, dev):
    """
    Input:
      - Parameters:
          * act_key (str): Confirmed disk action key from L2 checkpoint
            ('short_test', 'long_test', or 'abort_test').
          * dev (str): Target whole-disk device path (e.g. '/dev/sda').
      - External Sources:
          * Indirect smartctl subprocess execution via action_disk_selftest().

    Objective:
      Dispatch an operator-approved L2 disk diagnostic command to
      action_disk_selftest() and return its (ok, status_msg) outcome tuple,
      or (False, '<dev>: Unknown action.') for unrecognized keys.

    Output:
      - Return (tuple[bool, str]): (success, human-readable status message).
      - Side Effects: Sends SMART self-test or abort command to dev via
        smartctl for recognized action keys.

    Example Output:
      (True, '/dev/sda: Started SMART short background self-test.')
      (False, '/dev/sda: Unknown action.')
    """
    if act_key == 'short_test':
        return action_disk_selftest(dev, 'short')
    elif act_key == 'long_test':
        return action_disk_selftest(dev, 'long')
    elif act_key == 'abort_test':
        return action_disk_selftest(dev, 'abort')
    return False, f"{dev}: Unknown action."


################################################################################
# Progressive Reduction Rendering (Level 0 -> Level 1 -> Level 2)
################################################################################

def render_l2_checkpoint_box(meta, target_id, layout, checkpoint_btn=2, show_action_info=True, indent='  '):
    """
    Input:
      - Parameters:
          * meta (dict): Metadata dict from get_raid_action_info() or
            get_disk_item_meta() with keys 'is_Executable', 'title', 'risk',
            'kernel', 'info', 'impact'.
          * target_id (str): Focused device or array path (e.g. '/dev/md0').
          * layout (dict): Synchronized geometry dict from compute_layout().
          * checkpoint_btn (int): Focused button index for executable actions
            (0=Yes, 1=No, 2=Info & Impact; default 2).
          * show_action_info (bool): Expand the info & hardware impact drawer
            below the buttons when True (default True).
          * indent (str): Leading indentation prefix (default '  ').
      - External Sources:
          * Module ANSI constants YELLOW, CYAN, GREEN, RED, GRAY, WHITE, BOLD,
            BG_SEL, RESET; ncrush_sig() clock/env via make_box().

    Objective:
      Render the Level 2 focused box (either an interactive 3-option Hardware
      Action Checkpoint or a read-only SMART Attribute Deep-Dive Inspector)
      aligned to layout['outer_w'] with the animated ncrush signature embedded
      in its bottom-right border.

    Output:
      - Return (list[str]): Ordered list of ANSI-formatted box lines.
      - Side Effects: None (pure list builder; reads clock for animated sig).

    Example Output:
      [
          '  ╭─── mdamn Deep Point — Confirm Hardware Action: /dev/md0 ───╮',
          '  │   Target:   Pause Active Parity Check / Scrub              │',
          '  ╰──────────────────────────────────────────────────────────⬡─╯',
      ]
    """
    # Step 1: Select border accent and header summary based on executable vs. read-only mode.
    is_exec = meta.get('is_Executable', True)
    border_col = YELLOW if is_exec else CYAN
    title = (
        f'{YELLOW if is_exec else CYAN}{BOLD}mdamn Deep Point — '
        f'{"Confirm Hardware Action" if is_exec else "SMART Telemetry Inspector"}: {target_id}{RESET}'
    )

    body = [
        '',
        f'  {GRAY}Target:{RESET}   {WHITE}{BOLD}{meta["title"]}{RESET}',
        f'  {GRAY}Status:{RESET}   {meta["risk"]}',
        '',
    ]

    # Step 2: Render either the 3-button Yes/No/Info checkpoint bar or single Back button.
    if is_exec:
        btn_defs = [
            (0, '[y] Yes, Execute', GREEN),
            (1, '[n] No, Go Back',  RED),
            (2, '[i] Hide Details' if show_action_info else '[i] Info & Impact', CYAN),
        ]
        rendered_btns = []
        for b_idx, b_lbl, b_col in btn_defs:
            if b_idx == checkpoint_btn:
                rendered_btns.append(f'{BG_SEL}{b_col}{BOLD} ❯ {b_lbl} {RESET}')
            else:
                rendered_btns.append(f'   {b_col}{b_lbl}{RESET} ')
        body.append('  ' + '    '.join(rendered_btns))
        body.append('')
    else:
        body.append(f'  {BG_SEL}{CYAN}{BOLD} ❯ [Enter / q / Esc] Back to {target_id} Inspector {RESET}')
        body.append('')

    # Step 3: Append wrapped source, operational info, and hardware impact details and box it.
    if show_action_info or not is_exec:
        body.append('SEP')
        body.append(f'  {GRAY}Source:{RESET}   {WHITE}{meta["kernel"][:74]}{RESET}')
        info_lines = textwrap.wrap(meta['info'], width=72)
        for idx, iln in enumerate(info_lines):
            prefix = f'  {GRAY}(i) Info:{RESET} ' if idx == 0 else '            '
            body.append(f'{prefix}{WHITE}{iln}{RESET}')

        impact_lines = textwrap.wrap(meta['impact'], width=72)
        for idx, imln in enumerate(impact_lines):
            prefix = f'  {GRAY}Impact:{RESET}   ' if idx == 0 else '            '
            body.append(f'{prefix}{WHITE}{imln}{RESET}')

    return make_box(indent, title, body, target_outer_w=layout['outer_w'] + len(indent), border_col=border_col, sig=True, sig_animated=True)


def render_focused_raid_view(
    r,
    layout,
    sub_idx=0,
    show_raw_detail=False,
    l2_act=None,
    checkpoint_btn=2,
    show_action_info=True,
    status_msg=None,
    indent='  ',
):
    """
    Input:
      - Parameters:
          * r (dict): Focused RAID summary dictionary.
          * layout (dict): Synchronized geometry dict from compute_layout().
          * sub_idx (int): Selected action index at Level 1 (default 0).
          * show_raw_detail (bool): Append full mdadm --detail lines at Level 1
            when True (default False).
          * l2_act (str | None): Selected action key when drilled into Level 2,
            or None for Level 1 (default None).
          * checkpoint_btn (int): Focused L2 button index (default 2).
          * show_action_info (bool): Expand L2 info/impact drawer (default True).
          * status_msg (tuple[bool, str] | None): Optional recent action result
            banner (default None).
          * indent (str): Leading indentation prefix (default '  ').
      - External Sources:
          * Module ANSI color constants; ncrush_sig() clock/env for animated
            bottom-right marker.

    Objective:
      Render the focused Level 1 or Level 2 view for a single MDADM array with
      sibling cards reduced away.
      Processing rules:
        1. Always draw the 1-row RAID summary header card as parent context.
        2. When l2_act is set, close the parent card immediately and render
           only the L2 Hardware Action Checkpoint box beneath it.
        3. Otherwise at Level 1, render UUID/layout/chunk/events, live scrub
           progress, sector bookmark, optional status banner, and selectable
           RAID control menu.
        4. Optionally append raw mdadm --detail output and close the card with
           the animated ncrush signature.

    Output:
      - Return (tuple[list[str], int]): (rendered_lines, selected_line_index)
        for viewport scroll tracking.
      - Side Effects: None (pure string/list renderer; reads clock for sig).

    Example Output:
      (['  ╭──────...──────╮', '  │ /dev/md0 ... │', ...], 11)
    """
    # Step 1: Render the preserved 1-row RAID summary header card.
    r_w     = layout['raid_widths']
    inner_w = layout['inner_w']
    lines   = []
    sel_line_idx = 0

    lines.append(render_junction_line([], [inner_w - 2], '╭', '╮', '─', DARK_GRAY, indent))
    n_disks = len(r['disks'])
    mismatch_str = f'{RED}{r["mismatch"]} mismatches{RESET}' if r['mismatch'] else f'{GREEN}0 mismatches{RESET}'
    banner = (
        f'{BOLD}{WHITE}{r["md"]}{RESET} {GRAY}— {r["level"]} array · '
        f'{n_disks} member drive{"s" if n_disks != 1 else ""} · {mismatch_str}{RESET}'
    )
    if r['sync_str']:
        banner += f'  {DARK_GRAY}│{RESET}  {r["sync_str"]}'
    lines.append(render_full_span_row(banner, inner_w, DARK_GRAY, indent))

    lines.append(render_junction_line([inner_w - 2], r_w, '├', '┤', '─', DARK_GRAY, indent))
    hdr_cells = [f'{BOLD}{WHITE}{h}{RESET}' for h in layout['raid_headers']]
    lines.append(render_grid_row(hdr_cells, r_w, layout['raid_aligns'], DARK_GRAY, indent))
    lines.append(render_junction_line(r_w, r_w, '├', '┤', '─', DARK_GRAY, indent))

    r_cells = build_raid_cells(r, selected=False, expanded=True)
    lines.append(render_grid_row(r_cells, r_w, layout['raid_aligns'], DARK_GRAY, indent, selected=False))

    # Step 2: If drilled into Level 2, reduce away L1 menu and render checkpoint box only.
    if l2_act is not None:
        lines.append(render_junction_line(r_w, [], '╰', '╯', '─', DARK_GRAY, indent))
        meta = get_raid_action_info(l2_act, r)
        sel_line_idx = len(lines)
        lines.extend(render_l2_checkpoint_box(meta, r['md'], layout, checkpoint_btn, show_action_info, indent))
        return lines, sel_line_idx

    # Step 3: At Level 1, render live RAID metadata, scrub telemetry, and status banner.
    tel = r['sync_tel']
    lines.append(render_junction_line(r_w, [inner_w - 2], '├', '┤', '─', DARK_GRAY, indent))

    bar_col = CYAN if tel['sync_action'] == 'check' else (YELLOW if tel['is_paused'] else GREEN)
    spd_str = f"{tel['sync_speed_kb'] / 1024:.1f} MB/s" if tel['sync_speed_kb'] > 0 else "0.0 MB/s"
    eta_str = format_eta(tel['mdstat_finish']) if tel['mdstat_finish'] else (
        "Paused" if tel['is_paused'] else "Idle"
    )
    try:
        max_kb_int = int(tel['speed_max_raw'].split()[0])
        max_mb = f"{max_kb_int // 1000} MB/s"
    except (ValueError, IndexError):
        max_mb = f"{tel['speed_max_raw']} KB/s"

    lines.append(render_full_span_row(
        f'{GRAY}UUID:{RESET} {WHITE}{r["uuid"]}{RESET}   '
        f'{GRAY}Layout:{RESET} {WHITE}{r["layout"] or "N/A"}{RESET}   '
        f'{GRAY}Chunk:{RESET} {WHITE}{r["chunk_size"] or "N/A"}{RESET}   '
        f'{GRAY}Events:{RESET} {WHITE}{r["events"]}{RESET}',
        inner_w, DARK_GRAY, indent
    ))
    lines.append(render_full_span_row(
        f'{GRAY}Scrub:{RESET} {usage_bar(tel["pct"], 12, bar_col)} {BOLD}{WHITE}{tel["pct"]:.2f}%{RESET}   '
        f'{GRAY}Action:{RESET} {CYAN}{tel["sync_action"]}{RESET}   '
        f'{GRAY}Speed:{RESET} {WHITE}{spd_str}{RESET} (max {max_mb})   '
        f'{GRAY}ETA:{RESET} {YELLOW if tel["is_paused"] else WHITE}{eta_str}{RESET}',
        inner_w, DARK_GRAY, indent
    ))
    lines.append(render_full_span_row(
        f'{GRAY}Sector Bookmark:{RESET} {WHITE}{tel["cur_sectors"]:,}{RESET} / {GRAY}{tel["total_sectors"]:,}{RESET} '
        f'(saved sync_min: {YELLOW if tel["sync_min"] > 0 else GRAY}{tel["sync_min"]:,}{RESET})',
        inner_w, DARK_GRAY, indent
    ))

    if status_msg:
        ok, msg = status_msg
        lines.append(render_junction_line([inner_w - 2], [inner_w - 2], '├', '┤', '─', DARK_GRAY, indent))
        lines.append(render_full_span_row(f'{GREEN if ok else RED}{BOLD}➔ {msg}{RESET}', inner_w, DARK_GRAY, indent))

    # Step 4: Render selectable RAID action list, optional raw detail, and signed bottom border.
    lines.append(render_junction_line([inner_w - 2], [inner_w - 2], '├', '┤', '─', DARK_GRAY, indent))
    lines.append(render_full_span_row(
        f'{BOLD}{WHITE}Array Controls{RESET} {GRAY}(↑/↓: Select · Enter: Drill Down into Action · q/Esc/←: Back to Overview){RESET}',
        inner_w, DARK_GRAY, indent
    ))

    opts = build_raid_menu_options(r, show_raw_detail)
    sub_idx = max(0, min(sub_idx, len(opts) - 1))
    for idx, (act_k, label) in enumerate(opts):
        if idx == sub_idx:
            sel_line_idx = len(lines)
            hint = f'{CYAN}[Enter: Open]{RESET}' if act_k != 'back' else f'{CYAN}[Enter: Back]{RESET}'
            row_txt = f'{CYAN}{BOLD}❯ {label}{RESET}  {hint}'
            lines.append(render_full_span_row(row_txt, inner_w, DARK_GRAY, indent, bg=BG_SEL))
        else:
            lines.append(render_full_span_row(f'  {WHITE}{label}{RESET}', inner_w, DARK_GRAY, indent))

    if show_raw_detail:
        lines.append(render_junction_line([inner_w - 2], [inner_w - 2], '├', '┤', '─', DARK_GRAY, indent))
        lines.append(render_full_span_row(f'{BOLD}{CYAN}Raw mdadm --detail {r["md"]}:{RESET}', inner_w, DARK_GRAY, indent))
        for raw_ln in r['md_info'].splitlines():
            if raw_ln.strip():
                lines.append(render_full_span_row(f'  {GRAY}{raw_ln.strip()}{RESET}', inner_w, DARK_GRAY, indent))

    lines.append(render_junction_line([inner_w - 2], [], '╰', '╯', '─', DARK_GRAY, indent, sig=True, sig_animated=True))
    return lines, sel_line_idx


def render_focused_disk_view(
    d,
    layout,
    sub_idx=0,
    show_raw_smart=False,
    l2_sub=None,
    checkpoint_btn=2,
    show_action_info=True,
    status_msg=None,
    indent='  ',
):
    """
    Input:
      - Parameters:
          * d (dict): Enriched focused disk dictionary (RAID member or standalone).
          * layout (dict): Synchronized geometry dict from compute_layout().
          * sub_idx (int): Selected SMART attribute or action index at Level 1
            (default 0).
          * show_raw_smart (bool): Append full smartctl --all output when True
            (default False).
          * l2_sub (tuple | None): Selected (sub_type, sub_key, sub_obj) tuple
            when drilled into Level 2, or None for Level 1 (default None).
          * checkpoint_btn (int): Focused L2 button index (default 2).
          * show_action_info (bool): Expand L2 info/impact drawer (default True).
          * status_msg (tuple[bool, str] | None): Optional recent action banner
            (default None).
          * indent (str): Leading indentation prefix (default '  ').
      - External Sources:
          * Module ANSI color constants; ncrush_sig() clock/env for animated
            bottom-right marker.

    Objective:
      Render the focused Level 1 or Level 2 view for a single physical drive
      with all unrelated drives and arrays reduced away.
      Processing rules:
        1. Render the preserved 1-row drive summary header card.
        2. If l2_sub is active, close the parent summary card and render only
           the L2 SMART Deep-Dive / Self-Test Checkpoint box.
        3. At Level 1, render hardware identity (serial, firmware, media, form
           factor, SATA link) and lifecycle counters (POH, power/load cycles,
           UDMA CRC errors).
        4. Render cursor-selectable SMART attributes and latest self-test line.
        5. Render selectable drive diagnostics/navigation actions, optional
           raw smartctl output, and the signed bottom border.

    Output:
      - Return (tuple[list[str], int]): (rendered_lines, selected_line_index)
        for viewport scroll tracking.
      - Side Effects: None (pure string/list renderer; reads clock for sig).

    Example Output:
      (['  ╭──────...──────╮', '  │ /dev/sda — WDC WD120EMFZ ... │', ...], 13)
    """
    # Step 1: Render the preserved 1-row focused drive header card.
    d_w     = layout['disk_widths']
    inner_w = layout['inner_w']
    smart   = d['smart']
    lines   = []
    sel_line_idx = 0

    lines.append(render_junction_line([], [inner_w - 2], '╭', '╮', '─', DARK_GRAY, indent))
    role_str = f'RAID member of {d["raid_md"]} ({d["member_dev"]} · Slot {d["slot"]})' if d['raid_md'] else 'Standalone local disk'
    health_col = GREEN if 'PASS' in smart['health'].upper() or 'OK' in smart['health'].upper() else (
        RED if 'FAIL' in smart['health'].upper() else YELLOW
    )
    banner = (
        f'{BOLD}{CYAN}{d["dev"]}{RESET} {GRAY}— {d["model"]} · {role_str} · '
        f'SMART:{RESET} {health_col}{BOLD}{smart["health"]}{RESET}'
    )
    lines.append(render_full_span_row(banner, inner_w, DARK_GRAY, indent))

    lines.append(render_junction_line([inner_w - 2], d_w, '├', '┤', '─', DARK_GRAY, indent))
    hdrs = layout['disk_headers_raid'] if d['raid_md'] else layout['disk_headers_stnd']
    d_hdr_cells = [f'{BOLD}{WHITE}{h}{RESET}' for h in hdrs]
    lines.append(render_grid_row(d_hdr_cells, d_w, layout['disk_aligns'], DARK_GRAY, indent))
    lines.append(render_junction_line(d_w, d_w, '├', '┤', '─', DARK_GRAY, indent))

    d_cells = build_disk_cells(d, selected=False, expanded=True)
    lines.append(render_grid_row(d_cells, d_w, layout['disk_aligns'], DARK_GRAY, indent, selected=False))

    # Step 2: If drilled into Level 2, reduce away L1 attributes/actions and render L2 box.
    if l2_sub is not None:
        lines.append(render_junction_line(d_w, [], '╰', '╯', '─', DARK_GRAY, indent))
        sub_type, sub_key, sub_obj = l2_sub
        meta = get_disk_item_meta(sub_type, sub_key, sub_obj, d)
        sel_line_idx = len(lines)
        lines.extend(render_l2_checkpoint_box(meta, d['dev'], layout, checkpoint_btn, show_action_info, indent))
        return lines, sel_line_idx

    # Step 3: At Level 1, render hardware identity, lifecycle counters, and status banner.
    poh        = smart['poh']
    years      = poh // 8760
    days       = (poh % 8760) // 24
    poh_detail = f"{poh:,}h ({years}y {days}d)" if poh else "0h"
    sata_compact = re.sub(r'\s*\(current:.*?\)', '', smart['sata_ver']).strip()[:24]

    lines.append(render_junction_line(d_w, [inner_w - 2], '├', '┤', '─', DARK_GRAY, indent))
    lines.append(render_full_span_row(
        f'{GRAY}Serial:{RESET} {WHITE}{smart["serial"]}{RESET}   '
        f'{GRAY}Firmware:{RESET} {WHITE}{smart["firmware"]}{RESET}   '
        f'{GRAY}Media:{RESET} {WHITE}{smart["rotation"][:18]}{RESET}   '
        f'{GRAY}Form:{RESET} {WHITE}{smart["form_factor"]}{RESET}   '
        f'{GRAY}Link:{RESET} {WHITE}{sata_compact}{RESET}',
        inner_w, DARK_GRAY, indent
    ))
    lines.append(render_full_span_row(
        f'{GRAY}Power-On:{RESET} {WHITE}{poh_detail}{RESET}   '
        f'{GRAY}Power Cycles:{RESET} {WHITE}{smart["power_cycles"]}{RESET}   '
        f'{GRAY}Load/Stop Cycles:{RESET} {WHITE}{smart["load_cycles"]} / {smart["start_stop"]}{RESET}   '
        f'{GRAY}UDMA CRC Errors:{RESET} {RED if smart["udma_crc"] else GREEN}{smart["udma_crc"]}{RESET}',
        inner_w, DARK_GRAY, indent
    ))

    if status_msg:
        ok, msg = status_msg
        lines.append(render_junction_line([inner_w - 2], [inner_w - 2], '├', '┤', '─', DARK_GRAY, indent))
        lines.append(render_full_span_row(f'{GREEN if ok else RED}{BOLD}➔ {msg}{RESET}', inner_w, DARK_GRAY, indent))

    # Step 4: Render selectable SMART attribute rows and latest self-test summary.
    sub_items = get_disk_sub_items(d, show_raw_smart)
    sub_idx = max(0, min(sub_idx, len(sub_items) - 1))

    attr_items = [(idx, it) for idx, it in enumerate(sub_items) if it[0] == 'smart_attr']
    act_items  = [(idx, it) for idx, it in enumerate(sub_items) if it[0] == 'disk_act']

    if attr_items:
        lines.append(render_junction_line([inner_w - 2], [inner_w - 2], '├', '┤', '─', DARK_GRAY, indent))
        lines.append(render_full_span_row(
            f'{BOLD}{WHITE}SMART Telemetry{RESET} {GRAY}(↑/↓: Select Attribute · Enter: Inspect Deep Attribute Details){RESET}',
            inner_w, DARK_GRAY, indent
        ))
        lines.append(render_full_span_row(
            f'  {BOLD}{GRAY}{"ID":<4}  {"SMART Attribute":<28}  {"Val":<4}  {"Wrst":<4}  {"Thr":<4}  {"Raw Value"}{RESET}',
            inner_w, DARK_GRAY, indent
        ))
        for idx, (_, _, a) in attr_items:
            is_sel = (idx == sub_idx)
            if is_sel:
                sel_line_idx = len(lines)
            is_err_attr = a['id'] in (5, 187, 188, 196, 197, 198, 199) and a['raw_int'] > 0
            row_col  = RED if is_err_attr else WHITE
            raw_disp = a['raw'][:24]
            ptr      = f'{CYAN}{BOLD}❯{RESET}' if is_sel else ' '
            hint     = f'  {CYAN}[Enter: Explain]{RESET}' if is_sel else ''
            row_str  = (
                f'{ptr} {GRAY}{a["id"]:<4}{RESET}  '
                f'{row_col}{BOLD if is_sel else ""}{a["name"][:28]:<28}{RESET}  '
                f'{GRAY}{a["value"]:<4}  {a["worst"]:<4}  {a["thresh"]:<4}{RESET}  '
                f'{row_col}{raw_disp:<24}{RESET}{hint}'
            )
            lines.append(render_full_span_row(row_str, inner_w, DARK_GRAY, indent, bg=(BG_SEL if is_sel else '')))

    if smart['selftests']:
        st_compact = re.sub(r'\s{2,}', ' · ', smart['selftests'][0].lstrip('#').strip())
        lines.append(render_junction_line([inner_w - 2], [inner_w - 2], '├', '┤', '─', DARK_GRAY, indent))
        lines.append(render_full_span_row(f'{GRAY}Last Self-Test:{RESET} #{WHITE}{st_compact[:74]}{RESET}', inner_w, DARK_GRAY, indent))

    # Step 5: Render drive diagnostics/navigation actions, optional raw SMART, and signed border.
    lines.append(render_junction_line([inner_w - 2], [inner_w - 2], '├', '┤', '─', DARK_GRAY, indent))
    lines.append(render_full_span_row(
        f'{BOLD}{WHITE}Drive Diagnostics & Navigation{RESET} {GRAY}(↑/↓: Select · Enter: Drill Down · q/Esc/←: Back){RESET}',
        inner_w, DARK_GRAY, indent
    ))
    for idx, (_, act_k, label) in act_items:
        is_sel = (idx == sub_idx)
        if is_sel:
            sel_line_idx = len(lines)
            hint = f'{CYAN}[Enter: Open]{RESET}' if act_k != 'back' else f'{CYAN}[Enter: Back]{RESET}'
            lines.append(render_full_span_row(f'{CYAN}{BOLD}❯ {label}{RESET}  {hint}', inner_w, DARK_GRAY, indent, bg=BG_SEL))
        else:
            lines.append(render_full_span_row(f'  {WHITE}{label}{RESET}', inner_w, DARK_GRAY, indent))

    if show_raw_smart:
        lines.append(render_junction_line([inner_w - 2], [inner_w - 2], '├', '┤', '─', DARK_GRAY, indent))
        lines.append(render_full_span_row(f'{BOLD}{CYAN}Raw smartctl --all {d["dev"]}:{RESET}', inner_w, DARK_GRAY, indent))
        for raw_ln in smart['raw_out'].splitlines():
            if raw_ln.strip():
                lines.append(render_full_span_row(f'  {GRAY}{raw_ln.strip()}{RESET}', inner_w, DARK_GRAY, indent))

    lines.append(render_junction_line([inner_w - 2], [], '╰', '╯', '─', DARK_GRAY, indent, sig=True, sig_animated=True))
    return lines, sel_line_idx


def render_raid_card(
    r,
    layout,
    indent='  ',
    sel_type=None,
    sel_id=None,
    interactive=False,
    sig=False,
):
    """
    Input:
      - Parameters:
          * r (dict): RAID summary dictionary including member r['disks'].
          * layout (dict): Synchronized geometry dict from compute_layout().
          * indent (str): Leading indentation prefix (default '  ').
          * sel_type (str | None): Current interactive selection kind
            ('raid' or 'disk'; default None).
          * sel_id (str | None): Current interactive selected path (default None).
          * interactive (bool): Enable selection highlights, drill-down hints,
            and animated signature when True (default False).
          * sig (bool): Embed the ncrush ⬡/⬢ signature in the bottom border
            when this card is the last rendered card (default False).
      - External Sources:
          * Module ANSI color constants; ncrush_sig() clock/env when sig and
            interactive are True.

    Objective:
      Render a Level 0 Overview duf-style rounded card combining the RAID
      banner, 8-column array summary table, joined junction border, and
      9-column member drive table.

    Output:
      - Return (tuple[list[str], int | None]): (rendered_lines,
        selected_line_index_or_None).
      - Side Effects: None (pure renderer; reads clock only when sig and
        interactive are True).

    Example Output:
      (['  ╭──────...──────╮', '  │ /dev/md0 — raid6 array ... │', ...], 5)
    """
    # Step 1: Render card top border and RAID overview banner with mismatch/scrub status.
    r_w     = layout['raid_widths']
    d_w     = layout['disk_widths']
    inner_w = layout['inner_w']
    lines   = []
    sel_line_idx = None

    lines.append(render_junction_line([], [inner_w - 2], '╭', '╮', '─', DARK_GRAY, indent))
    n_disks = len(r['disks'])
    mismatch_str = f'{RED}{r["mismatch"]} mismatches{RESET}' if r['mismatch'] else f'{GREEN}0 mismatches{RESET}'
    banner = (
        f'{BOLD}{WHITE}{r["md"]}{RESET} {GRAY}— {r["level"]} array · '
        f'{n_disks} member drive{"s" if n_disks != 1 else ""} · {mismatch_str}{RESET}'
    )
    if r['sync_str']:
        banner += f'  {DARK_GRAY}│{RESET}  {r["sync_str"]}'
    lines.append(render_full_span_row(banner, inner_w, DARK_GRAY, indent))

    # Step 2: Render the 8-column RAID summary header and data row.
    lines.append(render_junction_line([inner_w - 2], r_w, '├', '┤', '─', DARK_GRAY, indent))
    hdr_cells = [f'{BOLD}{WHITE}{h}{RESET}' for h in layout['raid_headers']]
    lines.append(render_grid_row(hdr_cells, r_w, layout['raid_aligns'], DARK_GRAY, indent))
    lines.append(render_junction_line(r_w, r_w, '├', '┤', '─', DARK_GRAY, indent))

    is_r_sel = (interactive and sel_type == 'raid' and sel_id == r['md'])
    if is_r_sel:
        sel_line_idx = len(lines)
    r_hint = f'{CYAN}[Enter: Drill Into Array]{RESET}' if is_r_sel else ''
    r_cells = build_raid_cells(r, selected=is_r_sel)
    lines.append(render_grid_row(r_cells, r_w, layout['raid_aligns'], DARK_GRAY, indent, selected=is_r_sel, hint=r_hint))

    # Step 3: Render the joined 9-column member disks table and closing bottom border.
    if r['disks']:
        lines.append(render_junction_line(r_w, d_w, '├', '┤', '─', DARK_GRAY, indent))
        d_hdr_cells = [f'{BOLD}{WHITE}{h}{RESET}' for h in layout['disk_headers_raid']]
        lines.append(render_grid_row(d_hdr_cells, d_w, layout['disk_aligns'], DARK_GRAY, indent))
        lines.append(render_junction_line(d_w, d_w, '├', '┤', '─', DARK_GRAY, indent))

        for d in r['disks']:
            is_d_sel = (interactive and sel_type == 'disk' and sel_id == d['dev'])
            if is_d_sel:
                sel_line_idx = len(lines)
            d_hint = f'{CYAN}[Enter: Drill Into Drive]{RESET}' if is_d_sel else ''
            d_cells = build_disk_cells(d, selected=is_d_sel)
            lines.append(render_grid_row(d_cells, d_w, layout['disk_aligns'], DARK_GRAY, indent, selected=is_d_sel, hint=d_hint))

        lines.append(render_junction_line(d_w, [], '╰', '╯', '─', DARK_GRAY, indent, sig=sig, sig_animated=interactive))
    else:
        lines.append(render_junction_line(r_w, [], '╰', '╯', '─', DARK_GRAY, indent, sig=sig, sig_animated=interactive))

    return lines, sel_line_idx


def render_standalone_card(
    standalone_disks,
    layout,
    indent='  ',
    sel_type=None,
    sel_id=None,
    interactive=False,
):
    """
    Input:
      - Parameters:
          * standalone_disks (list[dict]): Enriched non-RAID physical disks.
          * layout (dict): Synchronized geometry dict from compute_layout().
          * indent (str): Leading indentation prefix (default '  ').
          * sel_type (str | None): Current interactive selection kind
            (default None).
          * sel_id (str | None): Current interactive selected path (default None).
          * interactive (bool): Enable selection highlight, drill-down hint,
            and animated ncrush signature when True (default False).
      - External Sources:
          * Module ANSI color constants; ncrush_sig() clock/env when
            interactive is True.

    Objective:
      Render the Level 0 Overview duf-style card for all standalone local
      non-RAID block devices with the ncrush signature embedded in its closing
      bottom-right border.

    Output:
      - Return (tuple[list[str], int | None]): (rendered_lines,
        selected_line_index_or_None).
      - Side Effects: None (pure renderer; reads clock only when interactive).

    Example Output:
      (['  ╭──────...──────╮', '  │ 2 standalone disks (local non-RAID block devices) │', ...], None)
    """
    d_w     = layout['disk_widths']
    inner_w = layout['inner_w']
    lines   = []
    sel_line_idx = None

    n_st = len(standalone_disks)
    lines.append(render_junction_line([], [inner_w - 2], '╭', '╮', '─', DARK_GRAY, indent))
    banner = f'{BOLD}{WHITE}{n_st} standalone disk{"s" if n_st != 1 else ""}{RESET} {GRAY}(local non-RAID block devices){RESET}'
    lines.append(render_full_span_row(banner, inner_w, DARK_GRAY, indent))
    lines.append(render_junction_line([inner_w - 2], d_w, '├', '┤', '─', DARK_GRAY, indent))

    d_hdr_cells = [f'{BOLD}{WHITE}{h}{RESET}' for h in layout['disk_headers_stnd']]
    lines.append(render_grid_row(d_hdr_cells, d_w, layout['disk_aligns'], DARK_GRAY, indent))
    lines.append(render_junction_line(d_w, d_w, '├', '┤', '─', DARK_GRAY, indent))

    for d in standalone_disks:
        is_d_sel = (interactive and sel_type == 'disk' and sel_id == d['dev'])
        if is_d_sel:
            sel_line_idx = len(lines)
        d_hint = f'{CYAN}[Enter: Drill Into Drive]{RESET}' if is_d_sel else ''
        d_cells = build_disk_cells(d, selected=is_d_sel)
        lines.append(render_grid_row(d_cells, d_w, layout['disk_aligns'], DARK_GRAY, indent, selected=is_d_sel, hint=d_hint))

    lines.append(render_junction_line(d_w, [], '╰', '╯', '─', DARK_GRAY, indent, sig=True, sig_animated=interactive))
    return lines, sel_line_idx


def render_static(telemetry):
    """
    Input:
      - Parameters:
          * telemetry (dict): Full telemetry bundle returned by
            collect_full_telemetry().
      - External Sources:
          * Standard output stream sys.stdout (via print()).

    Objective:
      Print the complete non-interactive duf-style RAID and standalone disk
      report to stdout (used by --static, non-TTY pipes/cron/MOTD, and final
      snapshot output upon leaving the interactive TUI), embedding the static
      ncrush signature on the final card only.

    Output:
      - Return (None): Prints rendered card lines directly to stdout.
      - Side Effects: Writes multi-line ANSI report to sys.stdout.

    Example Output:
      None  # prints rounded RAID + standalone disk cards to stdout
    """
    layout = compute_layout(telemetry)
    n_raids = len(telemetry['raids'])
    has_stnd = bool(telemetry['standalone'])
    for r_i, r in enumerate(telemetry['raids']):
        is_last_card = (r_i == n_raids - 1 and not has_stnd)
        c_lines, _ = render_raid_card(r, layout, indent=' ', interactive=False, sig=is_last_card)
        for ln in c_lines:
            print(ln)

    if has_stnd:
        s_lines, _ = render_standalone_card(telemetry['standalone'], layout, indent=' ', interactive=False)
        for ln in s_lines:
            print(ln)


################################################################################
# Interactive Terminal UI (Progressive Drill-Down: Level 0 -> Level 1 -> Level 2)
################################################################################

def _parse_key_from_fd(fd):
    """
    Input:
      - Parameters:
          * fd (int): Open file descriptor in cbreak/raw terminal mode
            (typically sys.stdin.fileno()).
      - External Sources:
          * Raw byte reads from terminal fd via os.read() and select.select().

    Objective:
      Decode a single keystroke, Unix/Emacs control key, Meta/Alt combo, or
      ANSI/VT100 escape sequence from fd into a canonical symbolic token
      ('UP', 'DOWN', 'LEFT', 'RIGHT', 'HOME', 'END', 'PGUP', 'PGDN', 'ALT_V',
      'ESC', 'ENTER', 'SPACE', 'BACKSPACE', 'CTRL_B', 'CTRL_C', 'CTRL_D',
      'CTRL_F', 'CTRL_L', 'CTRL_N', 'CTRL_P', 'CTRL_U', 'CTRL_V', or the
      literal UTF-8 character).

    Output:
      - Return (str): Canonical key name or single decoded character.
      - Side Effects: Consumes 1 to 4 bytes from fd.

    Example Output:
      'CTRL_L'
      'ENTER'
      'q'
    """
    ch = os.read(fd, 1).decode('utf-8', errors='ignore')
    if ch == '\x1b':
        rlist2, _, _ = select.select([fd], [], [], 0.04)
        if rlist2:
            ch2 = os.read(fd, 1).decode('utf-8', errors='ignore')
            if ch2 in ('v', 'V'):
                return 'ALT_V'
            if ch2 in ('[', 'O'):
                rlist3, _, _ = select.select([fd], [], [], 0.04)
                if rlist3:
                    ch3 = os.read(fd, 1).decode('utf-8', errors='ignore')
                    if ch3 == 'A': return 'UP'
                    if ch3 == 'B': return 'DOWN'
                    if ch3 == 'C': return 'RIGHT'
                    if ch3 == 'D': return 'LEFT'
                    if ch3 == 'H': return 'HOME'
                    if ch3 == 'F': return 'END'
                    if ch3 in ('1', '4', '5', '6', '7', '8'):
                        if select.select([fd], [], [], 0.02)[0]:
                            os.read(fd, 1)
                        if ch3 in ('1', '7'): return 'HOME'
                        if ch3 in ('4', '8'): return 'END'
                        return 'PGUP' if ch3 == '5' else 'PGDN'
        return 'ESC'
    elif ch in ('\r', '\n'):
        return 'ENTER'
    elif ch == ' ':
        return 'SPACE'
    elif ch in ('\x7f', '\x08'):
        return 'BACKSPACE'
    elif ch == '\x02':
        return 'CTRL_B'
    elif ch == '\x03':
        return 'CTRL_C'
    elif ch == '\x04':
        return 'CTRL_D'
    elif ch == '\x06':
        return 'CTRL_F'
    elif ch == '\x0c':
        return 'CTRL_L'
    elif ch == '\x0e':
        return 'CTRL_N'
    elif ch == '\x10':
        return 'CTRL_P'
    elif ch == '\x15':
        return 'CTRL_U'
    elif ch == '\x16':
        return 'CTRL_V'
    return ch


def read_key(timeout=2.0):
    """
    Input:
      - Parameters:
          * timeout (float): Maximum seconds to block waiting for input on
            stdin (default 2.0).
      - External Sources:
          * Terminal input stream sys.stdin (via select.select() and
            _parse_key_from_fd()).

    Objective:
      Wait up to timeout seconds for a keystroke on stdin and return its
      decoded symbolic key token, or None if the wait expires with no input.

    Output:
      - Return (str | None): Decoded key token from _parse_key_from_fd(), or
        None on timeout.
      - Side Effects: Reads pending keystroke bytes from sys.stdin when ready.

    Example Output:
      'DOWN'
      None
    """
    fd = sys.stdin.fileno()
    rlist, _, _ = select.select([fd], [], [], timeout)
    if not rlist:
        return None
    return _parse_key_from_fd(fd)


def read_key_pulsed(timeout=2.0, marker_pos=None, term_size=None, braille_pos=None):
    """
    Input:
      - Parameters:
          * timeout (float): Total wait budget in seconds before returning
            None so the TUI performs its 2-second sysfs refresh (default 2.0).
          * marker_pos (tuple[int, int] | None): 1-based (row, col) position
            of the bottom-right ⬡/⬢ marker for surgical 1-cell breathing
            updates (default None).
          * term_size (tuple[int, int] | None): Last rendered (cols, rows)
            terminal size used to detect window resizes (default None).
          * braille_pos (tuple[int, int] | None): 1-based (row, col) position
            of the bottom-left Braille heartbeat cell (default None).
      - External Sources:
          * Terminal input sys.stdin (select + os.read).
          * Terminal output sys.stdout (1-cell cursor-positioned pulse writes).
          * Monotonic clock (time.monotonic()) and terminal size
            (shutil.get_terminal_size()).

    Objective:
      Poll stdin in 60ms (~16 fps) ticks until timeout expires, returning
      immediately on any keystroke or terminal resize ('RESIZE') while
      smoothly animating both bottom-left Braille and bottom-right ⬡/⬢ border
      cells in one atomic CSI cursor-jump write without redrawing the frame.

    Output:
      - Return (str | None): Decoded key token, 'RESIZE' on terminal size
        change, or None when timeout elapses.
      - Side Effects: Reads from sys.stdin; writes cursor-positioned 1-cell
        ANSI pulse sequences to sys.stdout when braille_pos or marker_pos is
        provided.

    Example Output:
      'ENTER'
      'RESIZE'
      None
    """
    fd = sys.stdin.fileno()
    deadline = time.monotonic() + timeout
    tick = 0.06
    while True:
        rem = deadline - time.monotonic()
        if rem <= 0:
            return None
        rlist, _, _ = select.select([fd], [], [], min(tick, rem))
        if rlist:
            return _parse_key_from_fd(fd)
        if term_size is not None and shutil.get_terminal_size(term_size) != term_size:
            return 'RESIZE'
        pulse_buf = []
        if braille_pos is not None:
            br, bc = braille_pos
            pulse_buf.append(f'\033[{br};{bc}H{ncrush_braille(animated=True)}')
        if marker_pos is not None:
            r, c = marker_pos
            pulse_buf.append(f'\033[{r};{c}H{ncrush_sig(animated=True)}')
        if pulse_buf:
            sys.stdout.write(''.join(pulse_buf))
            sys.stdout.flush()


def build_selectable_items(telemetry):
    """
    Input:
      - Parameters:
          * telemetry (dict): Full telemetry bundle containing 'raids' and
            'standalone'.
      - External Sources: None.

    Objective:
      Flatten all RAID arrays, their member disks, and all standalone disks
      into the exact top-to-bottom linear cursor order displayed on the Level 0
      Overview screen.

    Output:
      - Return (list[tuple[str, str, dict]]): Ordered list of
        (item_type, device_path, item_dict) tuples where item_type is 'raid'
        or 'disk'.
      - Side Effects: None (pure function).

    Example Output:
      [
          ('raid', '/dev/md0', {...}),
          ('disk', '/dev/sda', {...}),
          ('disk', '/dev/nvme0n1', {...}),
      ]
    """
    items = []
    for r in telemetry['raids']:
        items.append(('raid', r['md'], r))
        for d in r['disks']:
            items.append(('disk', d['dev'], d))
    for d in telemetry['standalone']:
        items.append(('disk', d['dev'], d))
    return items


def build_breadcrumb(focus_target, l2_item):
    """
    Input:
      - Parameters:
          * focus_target (tuple[str, str] | None): None at Level 0 Overview, or
            ('raid' | 'disk', device_path) when drilled into Level 1/2.
          * l2_item (str | None): Short Level 2 label (action key or
            'SMART #<id>'), or None when at Level 0 or Level 1.
      - External Sources:
          * Module ANSI color constants CYAN, GRAY, YELLOW, DARK_GRAY, BOLD,
            RESET.

    Objective:
      Format the top navigation breadcrumb trail ('Overview ❯ /dev/md0 ❯ pause')
      highlighting the deepest active drill-down level.

    Output:
      - Return (str): ANSI-styled breadcrumb string joined by ' ❯ '.
      - Side Effects: None (pure function).

    Example Output:
      'Overview ❯ /dev/md0 ❯ pause'
    """
    crumbs = [f'{CYAN if focus_target is None else GRAY}Overview{RESET}']
    if focus_target is not None:
        f_type, f_id = focus_target
        is_l1 = (l2_item is None)
        crumbs.append(f'{CYAN if is_l1 else GRAY}{BOLD if is_l1 else ""}{f_id}{RESET}')
    if l2_item is not None:
        crumbs.append(f'{YELLOW}{BOLD}{l2_item}{RESET}')
    return f' {DARK_GRAY}❯{RESET} '.join(crumbs)


def run_interactive(telemetry):
    """
    Input:
      - Parameters:
          * telemetry (dict): Initial full telemetry bundle returned by
            collect_full_telemetry().
      - External Sources:
          * Terminal input/output streams sys.stdin and sys.stdout (alternate
            screen buffer, cbreak mode via tty/termios, window size via
            shutil.get_terminal_size()).
          * POSIX signals SIGINT and SIGTERM.
          * Live 2-second sysfs refreshes (refresh_raid_fast()), full parallel
            SMART rescans on 'R' (collect_full_telemetry()), and explicit L2
            hardware actions (execute_raid_action(), execute_disk_action()).

    Objective:
      Run the interactive progressive drill-down TUI event loop (Level 0
      Overview -> Level 1 Focused Array/Drive -> Level 2 Hardware Action
      Checkpoint / SMART Attribute Deep-Dive) with guaranteed terminal state
      restoration on normal quit, Ctrl-C, SIGTERM, or unexpected errors.
      Processing rules:
        1. Initialize navigation state (focus_target, sub_idx, l2_state,
           checkpoint_btn=2 defaulting to Info & Impact for safety).
        2. Save original termios settings, install SIGINT/SIGTERM cleanup
           handlers, enter alternate screen buffer with hidden cursor, and
           switch stdin to cbreak mode.
        3. Every loop iteration: refresh sysfs telemetry if >= 2.0s elapsed,
           render the active level (L0/L1/L2) with synchronized layout, apply
           viewport scrolling, and flush atomically to stdout.
        4. Wait up to 2.0s via read_key_pulsed() (animating the ⬡/⬢ marker),
           then dispatch keystrokes for L2, L1, or L0 state transitions.
        5. On exit, always restore termios and leave alternate screen in
           finally, then print a final static snapshot via render_static().

    Output:
      - Return (None): Returns cleanly after restoring the main terminal screen
        and printing the final static summary.
      - Side Effects: Enters/exits terminal alternate screen, toggles cbreak
        termios mode, registers SIGINT/SIGTERM handlers, writes full TUI frames
        to sys.stdout, and executes user-confirmed RAID/SMART hardware actions.

    Example Output:
      None  # interactive TUI exits cleanly and prints static summary to stdout
    """
    # Step 1: Initialize progressive drill-down navigation and checkpoint state.
    # Level 0 (Overview): focus_target is None
    # Level 1 (Focused Array or Drive): focus_target = ('raid' | 'disk', '/dev/mdX' | '/dev/sdX')
    # Level 2 (Bottom Point — Action Checkpoint or Attribute Deep-Dive):
    #   Previous Level 1 menu/table is REDUCED away!
    focus_target     = None    # None or ('raid'|'disk', id_str)
    sub_idx          = 0       # cursor index inside Level 1
    l2_state         = None    # None or ('raid_act', act_key) or ('disk_sub', (sub_type, sub_key, sub_obj))
    checkpoint_btn   = 2       # 0=Yes, 1=No, 2=Info & Impact
    show_action_info = True
    show_raw_detail  = False
    status_msg       = None
    cursor_idx       = 0
    scroll_offset    = 0
    show_help        = False
    recenter_pending = False
    recenter_cycle   = 0
    force_clear      = False

    # Step 2: Save original termios attributes and install signal-safe teardown hooks.
    fd = sys.stdin.fileno()
    old_settings = termios.tcgetattr(fd)

    def cleanup_term():
        """Input: closure fd/old_settings -> Objective: Restore termios, show cursor, and leave alt screen -> Output: None."""
        try:
            termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)
        except Exception:
            # Fail-open: best-effort termios restore during exit/signal
            # cleanup so we still emit cursor-show and alt-screen exit bytes.
            pass
        sys.stdout.write('\033[?25h\033[?1049l')
        sys.stdout.flush()

    def sig_handler(signum, frame):
        """Input: signum, frame -> Objective: Cleanly restore terminal and exit 0 on SIGINT/SIGTERM -> Output: exits 0."""
        cleanup_term()
        sys.exit(0)

    signal.signal(signal.SIGINT, sig_handler)
    signal.signal(signal.SIGTERM, sig_handler)

    # Step 3: Enter alternate screen buffer and run the render -> poll -> dispatch loop.
    try:
        sys.stdout.write('\033[?1049h\033[?25l')
        sys.stdout.flush()
        tty.setcbreak(fd)

        last_fast_refresh = time.time()

        while True:
            # Step 4: Perform periodic 2-second sysfs refresh and render active L0/L1/L2 frame.
            now = time.time()
            if now - last_fast_refresh >= 2.0:
                refresh_raid_fast(telemetry)
                last_fast_refresh = now

            items = build_selectable_items(telemetry)
            if not items:
                break
            cursor_idx = max(0, min(cursor_idx, len(items) - 1))
            sel_type, sel_id, sel_obj = items[cursor_idx]

            layout = compute_layout(telemetry)
            term_cols, term_rows = shutil.get_terminal_size((100, 35))
            lines = []
            selected_line_idx = 0

            # Determine breadcrumb label
            l2_label = None
            if l2_state is not None:
                if l2_state[0] == 'raid_act':
                    l2_label = l2_state[1]
                elif l2_state[0] == 'disk_sub':
                    _, s_key, s_obj = l2_state[1]
                    l2_label = f"SMART #{s_obj['id']}" if isinstance(s_obj, dict) else s_key

            crumb_str = build_breadcrumb(focus_target, l2_label)
            nav_help = (
                'Press ? / Esc / Enter to close help'
                if show_help else (
                    '↑/↓ · v/V: Pg · Enter: Drill Down · r/R: Refresh · ?: Help · q: Quit'
                    if focus_target is None else
                    '↑/↓ · v/V: Pg · Enter: Drill Down · Backspace/Esc/←: Up · ?: Help · q: Quit'
                )
            )
            lines.append(
                f'  {BOLD}{CYAN}mdamn{RESET} {GRAY}v{VERSION}{RESET}  '
                f'{DARK_GRAY}│{RESET}  {crumb_str}  '
                f'{DARK_GRAY}│{RESET}  {GRAY}{nav_help}{RESET}'
            )

            if show_help:
                h_lines, h_sel = render_keymap_help_view(layout, indent='  ')
                selected_line_idx = len(lines) + h_sel
                lines.extend(h_lines)
            # LEVEL 0: Full Overview (all RAID arrays + Standalone disks)
            elif focus_target is None:
                n_raids = len(telemetry['raids'])
                has_stnd = bool(telemetry['standalone'])
                for r_i, r in enumerate(telemetry['raids']):
                    c_lines, c_sel_idx = render_raid_card(
                        r,
                        layout,
                        indent='  ',
                        sel_type=sel_type,
                        sel_id=sel_id,
                        interactive=True,
                        sig=(r_i == n_raids - 1 and not has_stnd),
                    )
                    if c_sel_idx is not None:
                        selected_line_idx = len(lines) + c_sel_idx
                    lines.extend(c_lines)

                if has_stnd:
                    s_lines, s_sel_idx = render_standalone_card(
                        telemetry['standalone'],
                        layout,
                        indent='  ',
                        sel_type=sel_type,
                        sel_id=sel_id,
                        interactive=True,
                    )
                    if s_sel_idx is not None:
                        selected_line_idx = len(lines) + s_sel_idx
                    lines.extend(s_lines)

            # LEVEL 1 & LEVEL 2: Focused RAID Array (Other cards reduced away!)
            elif focus_target[0] == 'raid':
                r_obj = find_raid_obj(telemetry, focus_target[1])
                if not r_obj:
                    focus_target = None
                    l2_state = None
                    continue
                l2_act = l2_state[1] if (l2_state and l2_state[0] == 'raid_act') else None
                f_lines, f_sel_idx = render_focused_raid_view(
                    r_obj,
                    layout,
                    sub_idx=sub_idx,
                    show_raw_detail=show_raw_detail,
                    l2_act=l2_act,
                    checkpoint_btn=checkpoint_btn,
                    show_action_info=show_action_info,
                    status_msg=status_msg,
                    indent='  ',
                )
                selected_line_idx = len(lines) + (f_sel_idx or 0)
                lines.extend(f_lines)

            # LEVEL 1 & LEVEL 2: Focused Physical Drive (Other drives & cards reduced away!)
            elif focus_target[0] == 'disk':
                d_obj = find_disk_obj(telemetry, focus_target[1])
                if not d_obj:
                    focus_target = None
                    l2_state = None
                    continue
                l2_sub = l2_state[1] if (l2_state and l2_state[0] == 'disk_sub') else None
                f_lines, f_sel_idx = render_focused_disk_view(
                    d_obj,
                    layout,
                    sub_idx=sub_idx,
                    show_raw_smart=show_raw_detail,
                    l2_sub=l2_sub,
                    checkpoint_btn=checkpoint_btn,
                    show_action_info=show_action_info,
                    status_msg=status_msg,
                    indent='  ',
                )
                selected_line_idx = len(lines) + (f_sel_idx or 0)
                lines.extend(f_lines)

            if status_msg and focus_target is None:
                ok, msg = status_msg
                lines.append(f'  {GREEN if ok else RED}{BOLD}➔ {msg}{RESET}')

            lines.append(
                f'  {GRAY}Updated: {telemetry["updated_at"]} '
                f'(Live 2s sysfs telemetry · Press R for parallel SMART rescan){RESET}'
            )

            # Step 5: Compute viewport scroll window, flush frame, and wait for pulsed input.
            avail_rows = max(5, term_rows - 1)
            page_step = max(5, avail_rows - 8)
            half_step = max(3, page_step // 2)
            if recenter_pending:
                scroll_offset = recenter_scroll(selected_line_idx, len(lines), avail_rows, recenter_cycle - 1)
                recenter_pending = False
            else:
                if selected_line_idx < scroll_offset + 2:
                    scroll_offset = max(0, selected_line_idx - 2)
                elif selected_line_idx >= scroll_offset + avail_rows - 4:
                    scroll_offset = max(0, selected_line_idx - avail_rows + 5)
                scroll_offset = max(0, min(scroll_offset, max(0, len(lines) - avail_rows)))

            visible = lines[scroll_offset:scroll_offset + avail_rows]

            buf = ['\033[2J\033[H' if force_clear else '\033[H']
            force_clear = False
            for ln in visible:
                buf.append(f'{ln}\033[K\r\n')
            buf.append('\033[J')
            sys.stdout.write(''.join(buf))
            sys.stdout.flush()

            marker_pos = find_ncrush_marker(visible)
            braille_pos = find_ncrush_braille(visible)
            key = read_key_pulsed(timeout=2.0, marker_pos=marker_pos, term_size=(term_cols, term_rows), braille_pos=braille_pos)
            if key is None or key == 'RESIZE':
                continue

            if key == 'CTRL_C':
                break
            if key == 'CTRL_L':
                recenter_cycle = (recenter_cycle + 1) if recenter_cycle else 1
                recenter_pending = True
                force_clear = True
                continue
            recenter_cycle = 0

            if show_help:
                if key in ('?', 'ESC', 'ENTER', 'SPACE', 'q', 'Q', 'b', 'B', 'BACKSPACE'):
                    show_help = False
                continue

            if key == '?' and l2_state is None:
                show_help = True
                continue

            # Step 6: Dispatch Level 2 keystrokes (Hardware Checkpoint or SMART Deep-Dive).
            if l2_state is not None:
                if l2_state[0] == 'raid_act':
                    act_key = l2_state[1]
                    r_obj   = find_raid_obj(telemetry, focus_target[1])
                    if key in ('LEFT', 'UP', 'h', 'k'):
                        checkpoint_btn = (checkpoint_btn - 1) % 3
                    elif key in ('RIGHT', 'DOWN', 'l', 'j', '\t'):
                        checkpoint_btn = (checkpoint_btn + 1) % 3
                    elif key in ('y', 'Y'):
                        status_msg = execute_raid_action(act_key, focus_target[1])
                        l2_state = None
                        refresh_raid_fast(telemetry)
                    elif key in ('n', 'N', 'b', 'B', 'ESC', 'BACKSPACE', 'q'):
                        l2_state = None
                    elif key in ('i', 'I', '?'):
                        show_action_info = not show_action_info
                    elif key in ('ENTER', 'SPACE'):
                        if checkpoint_btn == 0:
                            status_msg = execute_raid_action(act_key, focus_target[1])
                            l2_state = None
                            refresh_raid_fast(telemetry)
                        elif checkpoint_btn == 1:
                            l2_state = None
                        else:
                            show_action_info = not show_action_info
                    continue

                elif l2_state[0] == 'disk_sub':
                    sub_type, sub_key, sub_obj = l2_state[1]
                    d_obj = find_disk_obj(telemetry, focus_target[1])
                    meta  = get_disk_item_meta(sub_type, sub_key, sub_obj, d_obj)
                    if not meta.get('is_Executable', False):
                        # Read-only SMART attribute deep-dive: any Enter/Esc/Backspace/Left returns to L1
                        if key in ('ENTER', 'SPACE', 'ESC', 'BACKSPACE', 'LEFT', 'b', 'B', 'q', 'n', 'i'):
                            l2_state = None
                        continue
                    else:
                        if key in ('LEFT', 'UP', 'h', 'k'):
                            checkpoint_btn = (checkpoint_btn - 1) % 3
                        elif key in ('RIGHT', 'DOWN', 'l', 'j', '\t'):
                            checkpoint_btn = (checkpoint_btn + 1) % 3
                        elif key in ('y', 'Y'):
                            status_msg = execute_disk_action(sub_key, focus_target[1])
                            l2_state = None
                        elif key in ('n', 'N', 'b', 'B', 'ESC', 'BACKSPACE', 'q'):
                            l2_state = None
                        elif key in ('i', 'I', '?'):
                            show_action_info = not show_action_info
                        elif key in ('ENTER', 'SPACE'):
                            if checkpoint_btn == 0:
                                status_msg = execute_disk_action(sub_key, focus_target[1])
                                l2_state = None
                            elif checkpoint_btn == 1:
                                l2_state = None
                            else:
                                show_action_info = not show_action_info
                        continue

            # Step 7: Dispatch Level 1 keystrokes (Focused RAID or Focused Drive menus).
            if focus_target is not None:
                if focus_target[0] == 'raid':
                    r_obj = find_raid_obj(telemetry, focus_target[1])
                    opts  = build_raid_menu_options(r_obj, show_raw_detail)
                    hotkey_map = {
                        'p': 'pause',
                        'r': 'resume',
                        'f': 'full_check',
                        'x': 'stop_reset',
                        'm': 'repair',
                        '1': 'spd_quiet',
                        '2': 'spd_normal',
                        '3': 'spd_turbo',
                        'd': 'toggle_raw',
                    }
                    if key in ('UP', 'k', 'CTRL_P'):
                        sub_idx = (sub_idx - 1) % len(opts)
                    elif key in ('DOWN', 'j', 'CTRL_N'):
                        sub_idx = (sub_idx + 1) % len(opts)
                    elif key in ('PGUP', 'V', 'ALT_V', 'CTRL_B'):
                        sub_idx = max(0, sub_idx - page_step)
                    elif key in ('PGDN', 'v', 'CTRL_V', 'CTRL_F'):
                        sub_idx = min(len(opts) - 1, sub_idx + page_step)
                    elif key == 'CTRL_U':
                        sub_idx = max(0, sub_idx - half_step)
                    elif key == 'CTRL_D':
                        sub_idx = min(len(opts) - 1, sub_idx + half_step)
                    elif key in ('HOME', 'g', '<'):
                        sub_idx = 0
                    elif key in ('END', 'G', '>'):
                        sub_idx = len(opts) - 1
                    elif key in ('ESC', 'BACKSPACE', 'LEFT', 'b', 'B', 'q'):
                        focus_target    = None
                        l2_state        = None
                        show_raw_detail = False
                        scroll_offset   = 0
                    elif key in ('ENTER', 'SPACE', 'RIGHT') or key in hotkey_map:
                        if key in hotkey_map:
                            act_key = hotkey_map[key]
                            for idx_o, (k_o, _) in enumerate(opts):
                                if k_o == act_key:
                                    sub_idx = idx_o
                                    break
                        else:
                            act_key = opts[sub_idx][0]

                        if act_key == 'toggle_raw':
                            show_raw_detail = not show_raw_detail
                        elif act_key == 'back':
                            focus_target    = None
                            l2_state        = None
                            show_raw_detail = False
                            scroll_offset   = 0
                        else:
                            # Drill down to Level 2 (and reduce Level 1 menu away!)
                            l2_state         = ('raid_act', act_key)
                            checkpoint_btn   = 2
                            show_action_info = True
                            status_msg       = None
                            scroll_offset    = 0
                    continue

                elif focus_target[0] == 'disk':
                    d_obj     = find_disk_obj(telemetry, focus_target[1])
                    sub_items = get_disk_sub_items(d_obj, show_raw_detail)
                    hotkey_map = {
                        's': 'short_test',
                        'l': 'long_test',
                        'x': 'abort_test',
                        'd': 'toggle_raw',
                    }
                    if key in ('UP', 'k', 'CTRL_P'):
                        sub_idx = (sub_idx - 1) % len(sub_items)
                    elif key in ('DOWN', 'j', 'CTRL_N'):
                        sub_idx = (sub_idx + 1) % len(sub_items)
                    elif key in ('PGUP', 'V', 'ALT_V', 'CTRL_B'):
                        sub_idx = max(0, sub_idx - page_step)
                    elif key in ('PGDN', 'v', 'CTRL_V', 'CTRL_F'):
                        sub_idx = min(len(sub_items) - 1, sub_idx + page_step)
                    elif key == 'CTRL_U':
                        sub_idx = max(0, sub_idx - half_step)
                    elif key == 'CTRL_D':
                        sub_idx = min(len(sub_items) - 1, sub_idx + half_step)
                    elif key in ('HOME', 'g', '<'):
                        sub_idx = 0
                    elif key in ('END', 'G', '>'):
                        sub_idx = len(sub_items) - 1
                    elif key in ('ESC', 'BACKSPACE', 'LEFT', 'b', 'B', 'q'):
                        focus_target    = None
                        l2_state        = None
                        show_raw_detail = False
                        scroll_offset   = 0
                    elif key in ('ENTER', 'SPACE', 'RIGHT') or key in hotkey_map:
                        if key in hotkey_map:
                            target_k = hotkey_map[key]
                            for idx_s, it_s in enumerate(sub_items):
                                if it_s[1] == target_k:
                                    sub_idx = idx_s
                                    break
                        chosen = sub_items[sub_idx]
                        s_type, s_key, s_obj = chosen
                        if s_key == 'toggle_raw':
                            show_raw_detail = not show_raw_detail
                        elif s_key == 'back':
                            focus_target    = None
                            l2_state        = None
                            show_raw_detail = False
                            scroll_offset   = 0
                        else:
                            # Drill down to Level 2 (and reduce Level 1 table/menu away!)
                            l2_state         = ('disk_sub', chosen)
                            checkpoint_btn   = 2
                            show_action_info = True
                            status_msg       = None
                            scroll_offset    = 0
                    continue

            # Step 8: Dispatch Level 0 Overview keystrokes (navigation, drill-in, refresh, quit).
            if key in ('q', 'Q', 'ESC'):
                break
            elif key in ('UP', 'k', 'CTRL_P'):
                cursor_idx = (cursor_idx - 1) % len(items)
            elif key in ('DOWN', 'j', 'CTRL_N'):
                cursor_idx = (cursor_idx + 1) % len(items)
            elif key in ('PGUP', 'V', 'ALT_V', 'CTRL_B'):
                cursor_idx = max(0, cursor_idx - page_step)
            elif key in ('PGDN', 'v', 'CTRL_V', 'CTRL_F'):
                cursor_idx = min(len(items) - 1, cursor_idx + page_step)
            elif key in ('u', 'CTRL_U'):
                cursor_idx = max(0, cursor_idx - half_step)
            elif key in ('d', 'CTRL_D'):
                cursor_idx = min(len(items) - 1, cursor_idx + half_step)
            elif key in ('HOME', 'g', '<'):
                cursor_idx = 0
            elif key in ('END', 'G', '>'):
                cursor_idx = len(items) - 1
            elif key in ('ENTER', 'SPACE', 'RIGHT'):
                # Drill into selected RAID array or physical drive (reducing other cards away!)
                focus_target    = (sel_type, sel_id)
                sub_idx         = 0
                l2_state        = None
                show_raw_detail = False
                status_msg      = None
                scroll_offset   = 0
            elif key == 'r':
                refresh_raid_fast(telemetry)
                status_msg = (True, "Refreshed live RAID telemetry.")
            elif key == 'R':
                telemetry = run_with_spinner(
                    'Rescanning SMART & RAID',
                    collect_full_telemetry,
                    clear_screen=True,
                    progress=True,
                )
                status_msg = (True, "Completed full parallel SMART & RAID hardware rescan.")

    finally:
        cleanup_term()

    render_static(telemetry)


################################################################################
# CLI & Main Entrypoint
################################################################################

def collect_storage_zero_trust() -> dict:
    """
    Input:
      - Parameters: None.
      - External Sources:
          * Files (read-only): /proc/mdstat, /sys/block/md*/md/{array_state,
            degraded,level,sync_action,mismatch_cnt}, /etc/mdadm/mdadm.conf.
          * os.geteuid() to detect unprivileged vs. root execution without
            ever escalating via sudo.

    Objective:
      Perform a strictly read-only, non-escalating Zero Trust storage posture
      check across active MDADM arrays: verify zero degraded arrays, inspect
      mismatch_cnt and sync_action, verify /etc/mdadm/mdadm.conf permissions,
      and report SMART coverage honestly (never silently invoking sudo).

    Output:
      - Return (dict): Keys verdict ('COMPLIANT'|'WARN'|'NON-COMPLIANT'),
        score_pct (int), privileged (bool), arrays (list[dict]), checks
        (list[dict]).
      - Side Effects: Strictly read-only /proc, /sys, and /etc file reads.

    Example Output:
      {
          'verdict': 'COMPLIANT',
          'score_pct': 100,
          'privileged': False,
          'arrays': [{'device': '/dev/md0', 'level': 'raid6', 'state': 'clean', 'degraded': 0, 'mismatch_cnt': 0, 'sync_action': 'idle'}],
          'checks': [{'name': 'MDADM Arrays', 'status': 'PASS', 'detail': '1/1 clean, 0 degraded'}],
      }
    """
    # Step 1: Discover active MDADM arrays from /proc/mdstat and read sysfs health.
    privileged = (os.geteuid() == 0)
    arrays = []
    checks = []

    mdstat_p = Path('/proc/mdstat')
    md_names = []
    if mdstat_p.is_file():
        try:
            for ln in mdstat_p.read_text(encoding='utf-8', errors='ignore').splitlines():
                m = re.match(r'^(md\d+)\s*:', ln)
                if m:
                    md_names.append(m.group(1))
        except OSError:
            pass

    degraded_any = False
    mismatch_any = False
    for md in sorted(md_names):
        base = Path(f'/sys/block/{md}/md')
        def _rd(fname: str, default: str = '') -> str:
            """Input: sysfs filename -> Objective: read single-line sysfs attribute safely -> Output: stripped string or default."""
            try:
                return (base / fname).read_text(encoding='utf-8', errors='ignore').strip()
            except OSError:
                return default
        deg_s = _rd('degraded', '0')
        deg = int(deg_s) if deg_s.isdigit() else 0
        mis_s = _rd('mismatch_cnt', '0')
        mis = int(mis_s) if mis_s.isdigit() else 0
        state = _rd('array_state', 'unknown')
        level = _rd('level', 'unknown')
        sync_act = _rd('sync_action', 'idle')
        if deg > 0 or state not in ('clean', 'active', 'active-idle'):
            degraded_any = True
        if mis > 0:
            mismatch_any = True
        arrays.append({
            'device': f'/dev/{md}',
            'level': level,
            'state': state,
            'degraded': deg,
            'mismatch_cnt': mis,
            'sync_action': sync_act,
        })

    if not arrays:
        checks.append({'name': 'MDADM Arrays', 'status': 'PASS', 'detail': 'No active MDADM arrays on host'})
    elif degraded_any:
        checks.append({'name': 'MDADM Arrays', 'status': 'FAIL', 'detail': f'Degraded or unhealthy array detected ({len(arrays)} total)'})
    elif mismatch_any:
        checks.append({'name': 'MDADM Arrays', 'status': 'WARN', 'detail': 'Non-zero mismatch_cnt detected; run scrub review'})
    else:
        checks.append({'name': 'MDADM Arrays', 'status': 'PASS', 'detail': f'{len(arrays)}/{len(arrays)} active & clean (0 degraded)'})

    conf_p = Path('/etc/mdadm/mdadm.conf')
    if conf_p.is_file():
        try:
            mode = conf_p.stat().st_mode & 0o777
            if mode & 0o002:
                checks.append({'name': 'mdadm.conf Perms', 'status': 'FAIL', 'detail': f'World-writable ({oct(mode)})'})
            else:
                checks.append({'name': 'mdadm.conf Perms', 'status': 'PASS', 'detail': f'Read-only verified ({oct(mode)})'})
        except OSError:
            checks.append({'name': 'mdadm.conf Perms', 'status': 'WARN', 'detail': 'Unable to stat /etc/mdadm/mdadm.conf'})
    else:
        checks.append({'name': 'mdadm.conf Perms', 'status': 'WARN', 'detail': '/etc/mdadm/mdadm.conf absent'})

    if privileged:
        checks.append({'name': 'Privilege Boundary', 'status': 'PASS', 'detail': 'Root mode (full SMART + MDADM access)'})
    else:
        checks.append({'name': 'Privilege Boundary', 'status': 'PASS', 'detail': 'Unprivileged -z (no silent sudo)'})

    score_map = {'PASS': 100, 'WARN': 50, 'FAIL': 0}
    score_pct = int(round(sum(score_map[c['status']] for c in checks) / max(1, len(checks))))
    verdict = 'NON-COMPLIANT' if any(c['status'] == 'FAIL' for c in checks) else ('WARN' if any(c['status'] == 'WARN' for c in checks) else 'COMPLIANT')
    return {
        'verdict': verdict,
        'score_pct': score_pct,
        'privileged': privileged,
        'arrays': arrays,
        'checks': checks,
    }


def render_zero_trust_static(zt: dict):
    """
    Input:
      - Parameters:
          * zt (dict): Storage Zero Trust payload from collect_storage_zero_trust().
      - External Sources: Terminal width via shutil.get_terminal_size().

    Objective:
      Render a crisp non-interactive ncrush Zero Trust Storage Posture box
      to stdout for 'mdamn -z' / 'raid -z'.

    Output:
      - Return (None): Writes formatted ANSI box to sys.stdout.
      - Side Effects: Prints Zero Trust storage card to stdout.

    Example Output:
      None  # prints boxed MDAMN ZERO TRUST card with symmetric ╰─⠋───⬡─╯ footer
    """
    cols = shutil.get_terminal_size((100, 32)).columns if sys.stdout.isatty() else 100
    outer_w = max(84, min(104, cols - 4))
    inner_w = outer_w - 2
    indent = '  '
    v = zt['verdict']
    vcol = GREEN if v == 'COMPLIANT' else (YELLOW if v == 'WARN' else RED)
    w_cols = [20, 8, max(24, inner_w - 36)]
    aligns = ['left', 'left', 'left']

    lines = [
        render_junction_line([], [inner_w - 2], '╭', '╮', '─', DARK_GRAY, indent),
        render_full_span_row(
            f'{BOLD}{CYAN}MDAMN ZERO TRUST{RESET} {GRAY}— {vcol}{BOLD}{v} ({zt["score_pct"]}%){RESET}  '
            f'{DARK_GRAY}│{RESET}  {GRAY}Read-Only Storage Integrity (no silent sudo){RESET}',
            inner_w, DARK_GRAY, indent,
        ),
        render_junction_line([inner_w - 2], w_cols, '├', '┤', '─', DARK_GRAY, indent),
        render_grid_row(
            [f'{BOLD}{WHITE}CHECK{RESET}', f'{BOLD}{WHITE}STATUS{RESET}', f'{BOLD}{WHITE}DETAIL{RESET}'],
            w_cols, aligns, DARK_GRAY, indent,
        ),
        render_junction_line(w_cols, w_cols, '├', '┤', '─', DARK_GRAY, indent),
    ]
    for ck in zt['checks']:
        st = ck['status']
        scol = GREEN if st == 'PASS' else (YELLOW if st == 'WARN' else RED)
        lines.append(render_grid_row(
            [f'{WHITE}{ck["name"]}{RESET}', f'{scol}■ {st}{RESET}', f'{GRAY}{ck["detail"]}{RESET}'],
            w_cols, aligns, DARK_GRAY, indent,
        ))
    if zt['arrays']:
        lines.append(render_junction_line(w_cols, [inner_w - 2], '├', '┤', '─', DARK_GRAY, indent))
        for a in zt['arrays']:
            scol = GREEN if a['degraded'] == 0 else RED
            lines.append(render_full_span_row(
                f'  {scol}■{RESET} {WHITE}{a["device"]}{RESET} {GRAY}({a["level"]}) · state={a["state"]} · '
                f'degraded={a["degraded"]} · mismatch={a["mismatch_cnt"]} · sync={a["sync_action"]}{RESET}',
                inner_w, DARK_GRAY, indent,
            ))
        lines.append(render_junction_line([inner_w - 2], [], '╰', '╯', '─', DARK_GRAY, indent, sig=True, sig_animated=False))
    else:
        lines.append(render_junction_line(w_cols, [], '╰', '╯', '─', DARK_GRAY, indent, sig=True, sig_animated=False))
    print()
    for ln in lines:
        print(ln)
    print()


def print_help():
    """
    Input:
      - Parameters: None.
      - External Sources:
          * Module constants VERSION, BOLD, CYAN, GRAY, RESET.
          * Standard output stream sys.stdout.

    Objective:
      Print CLI usage, direct RAID action flags, and interactive progressive
      drill-down keybindings to stdout.

    Output:
      - Return (None): Writes formatted help text to stdout.
      - Side Effects: Writes multi-line help text to sys.stdout.

    Example Output:
      None  # prints 'mdamn v18.1.0 — Linux MDADM & SMART TUI/CLI ...' to stdout
    """
    print(f"""{BOLD}{CYAN}mdamn{RESET} {GRAY}v{VERSION} — Linux MDADM & SMART TUI/CLI (ncrush UIUX Progressive Drill-Down){RESET}

Usage:
  mdamn [options]                Launch interactive arrow-key TUI (default in terminal)
  mdamn --static                 Print duf-style static table and exit (for cron / MOTD)

Options:
  -s, --static                   Static non-interactive output (auto-enabled when piped/cron)
  -z, --zero-trust               Strictly read-only Zero Trust storage check (no silent sudo; supports --json)
  --pause [md]                   Pause active check/scrub and preserve progress in sync_min
  --resume [md]                  Resume check/scrub from saved sync_min sector offset
  --check-full [md]              Reset sync_min=0 and start full parity check from 0%
  --stop-check [md]              Stop check and reset sync_min=0
  -h, --help                     Show this help message and exit
  -v, --version                  Show version information and exit

Progressive Drill-Down Controls:
  ↑ / ↓ (or k / j)               Move selection at current level
  Enter / Space / →              Drill down into selected Array, Drive, SMART Attribute, or Action
                                 (Automatically reduces parent tables/menus so only current focus remains)
  b / Backspace / Esc / ←        Go back up one level
  y / n / i                      At Bottom Action Checkpoint: Yes (Execute), No (Back), (i) Info & Impact
  r / R                          Fast MDADM refresh (r) or full parallel SMART rescan (R)
  q                              Go back / Quit interactive view
""")


def resolve_target_raids(arg_flag):
    """
    Input:
      - Parameters:
          * arg_flag (str): CLI flag name present in sys.argv (e.g. '--pause').
      - External Sources:
          * Process argv list sys.argv.
          * File /proc/mdstat via get_raids().

    Objective:
      Resolve the list of target MD arrays for a direct CLI control flag: if
      a positional device token immediately follows arg_flag (not starting
      with '-'), normalize it to '/dev/<target>' and return [target];
      otherwise return all discovered active arrays from get_raids().

    Output:
      - Return (list[str]): One or more '/dev/md<N>' device paths (or [] if
        none exist on the host).
      - Side Effects: Read-only /proc/mdstat read via get_raids().

    Example Output:
      ['/dev/md0']          # mdamn --pause md0
      ['/dev/md0', '/dev/md1']  # mdamn --pause (all arrays)
    """
    raids = get_raids()
    idx = sys.argv.index(arg_flag)
    if idx + 1 < len(sys.argv) and not sys.argv[idx + 1].startswith('-'):
        target = sys.argv[idx + 1]
        if not target.startswith('/dev/'):
            target = f'/dev/{target}'
        return [target]
    return raids


def main():
    """
    Input:
      - Parameters: None.
      - External Sources:
          * Process CLI arguments sys.argv.
          * Terminal TTY status sys.stdin.isatty() / sys.stdout.isatty() and
            theme detection via apply_ncrush_theme().
          * Root privilege / dependency checks (check_privileges(),
            check_deps()) and full hardware telemetry collection.

    Objective:
      Orchestrate the mdamn CLI/TUI lifecycle from argument dispatch through
      telemetry collection and mode selection.
      Processing rules:
        1. Handle unprivileged informational flags (--version/-v, --help/-h)
           immediately and exit 0.
        2. Enforce root privileges and required binaries (mdadm, smartctl,
           lsblk).
        3. Execute direct non-interactive RAID control flags (--pause,
           --resume, --check-full, --stop-check) against resolved target
           arrays and exit 0 (or exit 1 if no arrays exist).
        4. Collect full parallel RAID & SMART telemetry with a live Braille
           spinner on TTYs, then render either static output (--static /
           non-TTY) or launch the interactive progressive drill-down TUI.

    Output:
      - Return (None): Exits 0 on normal completion or 1 on fatal startup or
        missing-array errors.
      - Side Effects: Applies terminal theme, may re-exec under sudo, may
        write MD sysfs knobs for CLI action flags, writes report/TUI to stdout.

    Example Output:
      None  # exits 0 after printing 'mdamn v18.1.0', static tables, or TUI
    """
    # Step 1: Handle --version, --zero-trust (unprivileged), and --help before privilege escalation.
    if '--version' in sys.argv or '-v' in sys.argv:
        print(f"mdamn v{VERSION}")
        sys.exit(0)
    if '-z' in sys.argv or '--zero-trust' in sys.argv:
        want_json = '--json' in sys.argv
        if not want_json:
            apply_ncrush_theme()
        zt = collect_storage_zero_trust()
        if want_json:
            print(json.dumps(zt, indent=2))
        else:
            render_zero_trust_static(zt)
        sys.exit(0)
    apply_ncrush_theme()
    if '--help' in sys.argv or '-h' in sys.argv:
        print_help()
        sys.exit(0)

    # Step 2: Verify root privileges (re-execing via sudo if needed) and external tools.
    check_privileges()
    check_deps()

    # Step 3: Dispatch direct non-interactive CLI RAID control flags if supplied.
    for flag, fn in (
        ('--pause',      action_pause_check),
        ('--resume',     action_resume_check),
        ('--check-full', action_start_full_check),
        ('--stop-check', action_stop_reset_check),
    ):
        if flag in sys.argv:
            targets = resolve_target_raids(flag)
            if not targets:
                print(f'{RED}No MDADM RAID arrays found.{RESET}', file=sys.stderr)
                sys.exit(1)
            for md in targets:
                ok, msg = fn(md)
                col = GREEN if ok else RED
                print(f'{col}■ {msg}{RESET}')
            sys.exit(0)

    # Step 4: Collect full telemetry (with TTY spinner) and render static or interactive TUI.
    static_mode = (
        '--static' in sys.argv
        or '-s' in sys.argv
        or not sys.stdin.isatty()
        or not sys.stdout.isatty()
    )

    telemetry = run_with_spinner(
        'Scanning RAID & SMART',
        collect_full_telemetry,
        clear_screen=False,
        progress=True,
    )

    if static_mode:
        render_static(telemetry)
    else:
        run_interactive(telemetry)


if __name__ == '__main__':
    main()
