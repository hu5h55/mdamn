#!/usr/bin/env python3

################################################################################
# mdamn — Linux MDADM & SMART TUI/CLI (ncrush UIUX)
# Version: 18.0.2
################################################################################

VERSION = "18.0.2"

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
    """True when terminal supports 24-bit SGR (38;2;r;g;b); False on macOS Terminal.app / 256-color TTYs."""
    if os.environ.get('TERM_PROGRAM') == 'Apple_Terminal' or os.environ.get('TERM', '') in ('', 'dumb'):
        return False
    ct = os.environ.get('COLORTERM', '').lower()
    if ct in ('truecolor', '24bit'):
        return True
    return os.environ.get('TERM_PROGRAM', '') in (
        'iTerm.app', 'WezTerm', 'vscode', 'ghostty', 'Alacritty', 'kitty', 'Hyper',
    )


def _parse_osc11_lum(resp):
    m = re.search(r'rgb:([0-9a-fA-F]+)/([0-9a-fA-F]+)/([0-9a-fA-F]+)', resp)
    if not m:
        return None
    r, g, b = (int(ch, 16) / max(1, (16 ** len(ch)) - 1) for ch in m.groups())
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def detect_terminal_theme(timeout=0.12):
    """Auto-detect light vs dark via NCRUSH_THEME, live OSC 11 (tmux/screen aware), and COLORFGBG."""
    forced = os.environ.get('NCRUSH_THEME', '').strip().lower()
    if forced in ('dark', 'light'):
        return forced

    term = os.environ.get('TERM', '')
    in_screen = bool(os.environ.get('STY')) or term.startswith('screen')
    in_tmux = bool(os.environ.get('TMUX'))
    eff_timeout = min(timeout, 0.04) if in_tmux else timeout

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
                pass
            finally:
                if old is not None:
                    try:
                        termios.tcsetattr(in_fd, termios.TCSANOW, old)
                    except Exception:
                        pass
                if close_fd:
                    try:
                        os.close(in_fd)
                    except OSError:
                        pass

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
    return ANSI_RE.sub('', s)


def char_width(ch):
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ('W', 'F') else 1


def vis_len(s):
    return sum(char_width(c) for c in ANSI_RE.sub('', s))


def truncate_ansi(text, max_w):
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


def ncrush_sig(t=None, animated=True, truecolor=None):
    """Signature ncrush bottom-right ⬡/⬢ marker (border-toned nhex.c sigmoid pulse; 24-bit or 256-color)."""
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
    """Return 1-based (row, col) of the last visible ⬡/⬢ border marker, or None."""
    for r_idx in range(len(visible_lines) - 1, -1, -1):
        plain = ANSI_RE.sub('', visible_lines[r_idx])
        for ch in ('⬡', '⬢'):
            pos = plain.rfind(ch)
            if pos != -1:
                return (r_idx + 1, sum(char_width(c) for c in plain[:pos]) + 1)
    return None


def run_with_spinner(label, fn, *args, color=None, clear_screen=False, enabled=True, progress=False, **kwargs):
    """Run blocking `fn(*args, **kwargs)` with a live Braille spinner, percentage bar & active phase."""
    if not enabled or not sys.stdout.isatty():
        return fn(*args, **kwargs)

    if color is None:
        color = CYAN

    state = {'pct': None, 'detail': ''}
    state_lock = threading.Lock()
    result, err = [None], [None]
    finished = threading.Event()

    def _report(pct=None, detail=None, done=None, total=None):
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
        try:
            result[0] = fn(*args, **call_kwargs)
        except BaseException as exc:
            err[0] = exc
        finally:
            finished.set()

    t = threading.Thread(target=_worker, daemon=True)
    t.start()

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
        if not clear_screen:
            sys.stdout.write('\033[2K\r\033[?25h')
            sys.stdout.flush()

    if err[0] is not None:
        raise err[0]
    return result[0]


def fade_line(s):
    return f'{DARK_GRAY}{ANSI_RE.sub("", s)}{RESET}'


def pad_cell(s, width, align='left', bg=''):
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
    Build a horizontal box border line that cleanly merges/splits vertical column boundaries
    between a table section above (left_widths) and a table section below (right_widths).
    """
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
    if sig and len(chars) >= 3 and chars[-2] == fill_ch:
        body = f'{"".join(chars[:-2])}{RESET}{ncrush_sig(animated=sig_animated)}{col}{chars[-1]}'
    else:
        body = ''.join(chars)
    return f'{indent}{col}{left_ch}{body}{right_ch}{RESET}'


def render_grid_row(cells, widths, aligns=None, col=None, indent='', selected=False, hint=''):
    """Render a single row inside a duf-style grid table."""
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
    """Render a full-width spanned row inside a duf box (│ text ... │), truncating if longer than inner width."""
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
    """Render a closed rounded box (╭─── title ───╮ ... ╰────╯) with exact right-edge alignment."""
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
    if sig and inner_w >= 3:
        bot = f'{"─" * (inner_w - 2)}{RESET}{ncrush_sig(animated=sig_animated)}{border_col}─'
    else:
        bot = '─' * inner_w
    out.append(f'{indent}{border_col}╰{bot}╯{RESET}')
    return out


################################################################################
# System & Privilege Helpers
################################################################################

def run(cmd):
    try:
        r = subprocess.run(cmd, shell=True, capture_output=True, text=True)
        return r.stdout
    except Exception:
        return ''


def read_sysfs(path, default=''):
    try:
        with open(path, 'r') as f:
            return f.read().strip()
    except OSError:
        return default


def write_sysfs(path, value):
    with open(path, 'w') as f:
        f.write(f'{value}\n')


def kb_to_human(kb):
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
    pct   = max(0.0, min(100.0, float(pct)))
    fill  = int(round(pct * width / 100.0))
    empty = width - fill
    if fill_col is None:
        fill_col = RED if pct > 80 else YELLOW if pct > 60 else GREEN
    return f'{GRAY}[{RESET}{fill_col}{"#" * fill}{DARK_GRAY}{"." * empty}{GRAY}]{RESET}'


def check_privileges():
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
    for cmd in ('mdadm', 'smartctl', 'lsblk'):
        if not shutil.which(cmd):
            print(f'{RED}ERROR: Missing system dependency: {cmd}{RESET}', file=sys.stderr)
            print(f'Install with: {WHITE}sudo apt install -y mdadm smartmontools util-linux{RESET}', file=sys.stderr)
            sys.exit(1)


################################################################################
# RAID & Disk Control Actions
################################################################################

def get_md_sysfs_dir(md):
    md_short = os.path.basename(md)
    return f'/sys/block/{md_short}/md'


def get_md_sync_telemetry(md):
    """Read detailed sync/check state from /sys/block/mdX/md/ and /proc/mdstat."""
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

    cur_sectors = 0
    m_comp = re.match(r'(\d+)\s*/\s*(\d+)', sync_completed)
    if m_comp:
        cur_sectors   = int(m_comp.group(1))
        total_sectors = int(m_comp.group(2))
    elif sync_action == 'idle' and sync_min > 0:
        cur_sectors = sync_min

    pct = (cur_sectors / total_sectors * 100.0) if total_sectors > 0 else 0.0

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
    sys_dir = get_md_sysfs_dir(md)
    try:
        write_sysfs(f'{sys_dir}/sync_action', 'idle')
        write_sysfs(f'{sys_dir}/sync_min', '0')
        write_sysfs(f'{sys_dir}/sync_max', 'max')
        return True, f"{md}: Stopped check and reset saved position (sync_min=0)."
    except OSError as e:
        return False, f"{md}: Failed to stop/reset check: {e}"


def action_start_repair(md):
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
    sys_dir = get_md_sysfs_dir(md)
    try:
        write_sysfs(f'{sys_dir}/sync_speed_min', str(min_kb))
        write_sysfs(f'{sys_dir}/sync_speed_max', str(max_kb))
        return True, f"{md}: Set scrub speed profile to {label} ({min_kb:,} – {max_kb:,} KB/s)."
    except OSError as e:
        return False, f"{md}: Failed to set speed limits: {e}"


def action_disk_selftest(dev, test_type):
    """Trigger a SMART background self-test (short, long, or X to abort)."""
    cmd = f'smartctl -X {dev}' if test_type == 'abort' else f'smartctl -t {test_type} {dev}'
    try:
        r = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=10)
        if r.returncode == 0 or 'Testing has begun' in r.stdout or 'aborted' in r.stdout.lower():
            if test_type == 'abort':
                return True, f"{dev}: Aborted running SMART self-test."
            return True, f"{dev}: Started SMART {test_type} background self-test."
        err = (r.stdout + ' ' + r.stderr).strip().splitlines()[-1] if (r.stdout or r.stderr) else 'smartctl error'
        return False, f"{dev}: SMART command returned: {err[:60]}"
    except Exception as e:
        return False, f"{dev}: Failed to run smartctl: {e}"


################################################################################
# Info Gathering (Generic Hardware Discovery + Parallel SMART)
################################################################################

def format_eta(min_str):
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
    raids = []
    try:
        for line in open('/proc/mdstat'):
            if re.match(r'^md\d+\s*:', line):
                raids.append('/dev/' + line.split(':')[0].strip())
    except OSError:
        pass
    return sorted(raids)


def strip_partition_suffix(dev):
    if re.match(r'^/dev/(nvme\d+n\d+|mmcblk\d+|loop\d+)p\d+$', dev):
        return re.sub(r'p\d+$', '', dev)
    return re.sub(r'\d+$', '', dev)


def get_all_devs(lsblk_map):
    devs = []
    for dev, blk in sorted(lsblk_map.items()):
        if blk.get('type') == 'disk' and not re.match(r'^/dev/(md|mapper|loop|zram|ram|dm-)', dev):
            devs.append(dev)
    return devs


def get_disk_type(dev):
    base = os.path.basename(dev)
    if base.startswith('nvme'):
        return 'NVMe'
    try:
        rot = open(f'/sys/block/{base}/queue/rotational').read().strip()
        return 'HDD' if rot == '1' else 'SSD'
    except OSError:
        return 'UNK'


def get_lsblk_map():
    out = run('lsblk -J -o NAME,SIZE,TYPE,FSTYPE,MOUNTPOINT,MODEL,SERIAL,REV,ROTA,TRAN 2>/dev/null')
    dev_map = {}
    try:
        data = json.loads(out)
        for blk in data.get('blockdevices', []):
            name = blk.get('name', '')
            if name:
                dev_map[f'/dev/{name}'] = blk
    except Exception:
        pass
    return dev_map


def get_disks_from_lsblk(lsblk_map, filter_devs):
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
    remove_bases = {strip_partition_suffix(d) for d in remove}
    return [d for d in all_devs if strip_partition_suffix(d) not in remove_bases]


def parse_df_for_md(md, df_out):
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
    def field(label):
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

    df_info  = parse_df_for_md(md, df_out)
    sync_tel = get_md_sync_telemetry(md)
    mismatch = sync_tel['mismatch']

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
    if on_progress:
        on_progress(pct=8, detail='lsblk & /proc/mdstat')
    df_out     = run('df -hPT 2>/dev/null')
    lsblk_map  = get_lsblk_map()
    all_devs   = get_all_devs(lsblk_map)
    raids      = get_raids()
    non_raid   = list(all_devs)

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
    df_out = telemetry.get('df_out') or run('df -hPT 2>/dev/null')
    for i, r in enumerate(telemetry['raids']):
        md      = r['md']
        md_info = r['md_info']
        updated = parse_raid_summary(md, md_info, df_out)
        updated['disks'] = r['disks']
        telemetry['raids'][i] = updated
    telemetry['updated_at'] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def find_disk_obj(telemetry, dev_id):
    for r in telemetry['raids']:
        for d in r['disks']:
            if d['dev'] == dev_id:
                return d
    for d in telemetry['standalone']:
        if d['dev'] == dev_id:
            return d
    return None


def find_raid_obj(telemetry, md_id):
    for r in telemetry['raids']:
        if r['md'] == md_id:
            return r
    return None


################################################################################
# duf-Style Table Layout & Formatting Engine
################################################################################

def fmt_model(d):
    m = d['model']
    return (m[:22] + '..') if len(m) > 24 else m


def fmt_serial(d):
    s = d['smart']['serial']
    return ('..' + s[-6:]) if len(s) > 6 else s


def fmt_poh(d):
    poh = d['smart']['poh']
    if not poh:
        return '0h'
    if poh >= 1000:
        return f'{poh / 1000:.1f}k'
    return f'{poh}h'


def fmt_temp(d):
    t = d['smart']['temp']
    return f'{t}°C' if t > 0 else 'N/A'


def fmt_errs(d):
    smart = d['smart']
    errs = []
    if smart['pend']:    errs.append(f'P:{smart["pend"]}')
    if smart['uncorr']:  errs.append(f'U:{smart["uncorr"]}')
    if smart['realloc']: errs.append(f'R:{smart["realloc"]}')
    return ' '.join(errs) if errs else '0'


def fmt_disk_mounts(d):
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
    if d['raid_md']:
        st = d['state_txt'] or d['md_state'] or 'unknown'
        return st
    return fmt_disk_mounts(d)


def build_raid_cells(r, selected=False, expanded=False):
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
    """Compute synchronized duf-style column widths across the RAID table and Disk tables."""
    raid_headers = ['ARRAY', 'MOUNTED ON', 'LEVEL', 'SIZE', 'USED', 'AVAIL', 'USE%', 'STATE']
    raid_aligns  = ['left',  'left',       'left',  'right', 'right', 'right', 'left', 'left']
    raid_widths  = [len(h) for h in raid_headers]

    for r in telemetry['raids']:
        cells = build_raid_cells(r, selected=True, expanded=True)
        for i, c in enumerate(cells):
            raid_widths[i] = max(raid_widths[i], vis_len(c))

    disk_headers_raid = ['DEVICE', 'MODEL', 'SERIAL', 'SIZE', 'TYPE', 'POH', 'TEMP', 'ERRORS', 'STATE']
    disk_headers_stnd = ['DEVICE', 'MODEL', 'SERIAL', 'SIZE', 'TYPE', 'POH', 'TEMP', 'ERRORS', 'MOUNTED ON']
    disk_aligns       = ['left',   'left',  'left',   'right', 'left', 'right', 'right', 'right', 'left']
    disk_widths       = [max(len(h1), len(h2)) for h1, h2 in zip(disk_headers_raid, disk_headers_stnd)]

    all_disks = [d for r in telemetry['raids'] for d in r['disks']] + list(telemetry['standalone'])
    for d in all_disks:
        cells = build_disk_cells(d, selected=True, expanded=True)
        for i, c in enumerate(cells):
            disk_widths[i] = max(disk_widths[i], vis_len(c))

    def total_inner(w_list):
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
    """Build ordered list of selectable sub-items inside an expanded disk drawer."""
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
    """Return deep L2 checkpoint metadata for a selected SMART attribute or disk action."""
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

    # Disk actions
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
    """Return structured (i) Information and (i) Hardware & Data Impact metadata for a RAID action."""
    md_short = os.path.basename(r['md'])
    sys_path = f'/sys/block/{md_short}/md'
    total_d  = r['total']
    size_str = r['size']
    dev_sz   = r['dev_size']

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
    return catalog.get(act_key, {
        'is_Executable': False,
        'title':  'Back to Overview',
        'risk':   f'{CYAN}■ ZERO HARDWARE IMPACT{RESET}',
        'kernel': 'None',
        'info':   'Navigation action.',
        'impact': 'Zero disk I/O.',
    })


def execute_raid_action(act_key, md):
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
    Render the bottom-level (Level 2) view.
    Previous menus/tables are REDUCED to a single compact context header above this box!
    """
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
    Level 1 & Level 2 Focused RAID View:
    - Other cards (Standalone disks, other arrays) are reduced away so we focus on this RAID.
    - At Level 1: Shows the RAID summary header row + interactive RAID Action list inside the duf card.
    - At Level 2 (bottom): Reduces the Level 1 menu and member disk table away, leaving only the
      1-row RAID summary bar + the focused L2 Checkpoint box!
    """
    r_w     = layout['raid_widths']
    inner_w = layout['inner_w']
    lines   = []
    sel_line_idx = 0

    # Top of RAID duf card (always preserved as reduced parent context)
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

    # If at Level 2 (bottom point!), REDUCE the Level 1 menu away — close the parent summary card
    # and show only the selected action's L2 checkpoint box!
    if l2_act is not None:
        lines.append(render_junction_line(r_w, [], '╰', '╯', '─', DARK_GRAY, indent))
        meta = get_raid_action_info(l2_act, r)
        sel_line_idx = len(lines)
        lines.extend(render_l2_checkpoint_box(meta, r['md'], layout, checkpoint_btn, show_action_info, indent))
        return lines, sel_line_idx

    # Otherwise at Level 1: Render interactive RAID telemetry & action selector inside the duf card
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
    Level 1 & Level 2 Focused Drive View:
    - All other drives and arrays are REDUCED away so only the selected drive is shown!
    - At Level 1: Shows the 1-row summary for this drive + interactive SMART attributes & drive actions.
    - At Level 2 (bottom): Reduces the Level 1 attribute table & action list away, leaving only
      the 1-row drive summary + the deep Attribute Inspector / Self-Test Checkpoint box!
    """
    d_w     = layout['disk_widths']
    inner_w = layout['inner_w']
    smart   = d['smart']
    lines   = []
    sel_line_idx = 0

    # Top of focused Drive duf card (always preserved as reduced parent context)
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

    # If at Level 2 (bottom point!), REDUCE the Level 1 SMART table & menu away!
    if l2_sub is not None:
        lines.append(render_junction_line(d_w, [], '╰', '╯', '─', DARK_GRAY, indent))
        sub_type, sub_key, sub_obj = l2_sub
        meta = get_disk_item_meta(sub_type, sub_key, sub_obj, d)
        sel_line_idx = len(lines)
        lines.extend(render_l2_checkpoint_box(meta, d['dev'], layout, checkpoint_btn, show_action_info, indent))
        return lines, sel_line_idx

    # Otherwise at Level 1: Show hardware summary + selectable SMART attributes + drive actions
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
    """Render Level 0 Overview duf card for a RAID array and its member disks."""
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
    """Render Level 0 Overview duf card for all standalone (non-RAID) disks."""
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
    """Print the duf-style static RAID & Disk report (used by --static and non-TTY callers)."""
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
    ch = os.read(fd, 1).decode('utf-8', errors='ignore')
    if ch == '\x1b':
        rlist2, _, _ = select.select([fd], [], [], 0.04)
        if rlist2:
            ch2 = os.read(fd, 1).decode('utf-8', errors='ignore')
            if ch2 in ('[', 'O'):
                rlist3, _, _ = select.select([fd], [], [], 0.04)
                if rlist3:
                    ch3 = os.read(fd, 1).decode('utf-8', errors='ignore')
                    if ch3 == 'A': return 'UP'
                    if ch3 == 'B': return 'DOWN'
                    if ch3 == 'C': return 'RIGHT'
                    if ch3 == 'D': return 'LEFT'
                    if ch3 in ('5', '6'):
                        if select.select([fd], [], [], 0.02)[0]:
                            os.read(fd, 1)
                        return 'PGUP' if ch3 == '5' else 'PGDN'
        return 'ESC'
    elif ch in ('\r', '\n'):
        return 'ENTER'
    elif ch == ' ':
        return 'SPACE'
    elif ch in ('\x7f', '\x08'):
        return 'BACKSPACE'
    elif ch == '\x03':
        return 'CTRL_C'
    return ch


def read_key(timeout=2.0):
    fd = sys.stdin.fileno()
    rlist, _, _ = select.select([fd], [], [], timeout)
    if not rlist:
        return None
    return _parse_key_from_fd(fd)


def read_key_pulsed(timeout=2.0, marker_pos=None, term_size=None):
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
        if marker_pos is not None:
            r, c = marker_pos
            sys.stdout.write(f'\033[{r};{c}H{ncrush_sig(animated=True)}')
            sys.stdout.flush()


def build_selectable_items(telemetry):
    items = []
    for r in telemetry['raids']:
        items.append(('raid', r['md'], r))
        for d in r['disks']:
            items.append(('disk', d['dev'], d))
    for d in telemetry['standalone']:
        items.append(('disk', d['dev'], d))
    return items


def build_breadcrumb(focus_target, l2_item):
    """Build a visual breadcrumb trail showing where we are in the drill-down hierarchy."""
    crumbs = [f'{CYAN if focus_target is None else GRAY}Overview{RESET}']
    if focus_target is not None:
        f_type, f_id = focus_target
        is_l1 = (l2_item is None)
        crumbs.append(f'{CYAN if is_l1 else GRAY}{BOLD if is_l1 else ""}{f_id}{RESET}')
    if l2_item is not None:
        crumbs.append(f'{YELLOW}{BOLD}{l2_item}{RESET}')
    return f' {DARK_GRAY}❯{RESET} '.join(crumbs)


def run_interactive(telemetry):
    # Drill-down hierarchy state:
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

    fd = sys.stdin.fileno()
    old_settings = termios.tcgetattr(fd)

    def cleanup_term():
        try:
            termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)
        except Exception:
            pass
        sys.stdout.write('\033[?25h\033[?1049l')
        sys.stdout.flush()

    def sig_handler(signum, frame):
        cleanup_term()
        sys.exit(0)

    signal.signal(signal.SIGINT, sig_handler)
    signal.signal(signal.SIGTERM, sig_handler)

    try:
        sys.stdout.write('\033[?1049h\033[?25l')
        sys.stdout.flush()
        tty.setcbreak(fd)

        last_fast_refresh = time.time()

        while True:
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
                '↑/↓: Select · Enter: Drill Down · r/R: Refresh · q: Quit'
                if focus_target is None else
                '↑/↓: Select · Enter: Drill Down · Backspace/Esc/←: Up One Level · q: Quit'
            )
            lines.append(
                f'  {BOLD}{CYAN}mdamn{RESET} {GRAY}v{VERSION}{RESET}  '
                f'{DARK_GRAY}│{RESET}  {crumb_str}  '
                f'{DARK_GRAY}│{RESET}  {GRAY}{nav_help}{RESET}'
            )

            # LEVEL 0: Full Overview (all RAID arrays + Standalone disks)
            if focus_target is None:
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

            avail_rows = max(5, term_rows - 1)
            if selected_line_idx < scroll_offset + 2:
                scroll_offset = max(0, selected_line_idx - 2)
            elif selected_line_idx >= scroll_offset + avail_rows - 4:
                scroll_offset = max(0, selected_line_idx - avail_rows + 5)
            scroll_offset = max(0, min(scroll_offset, max(0, len(lines) - avail_rows)))

            visible = lines[scroll_offset:scroll_offset + avail_rows]

            buf = ['\033[H']
            for ln in visible:
                buf.append(f'{ln}\033[K\r\n')
            buf.append('\033[J')
            sys.stdout.write(''.join(buf))
            sys.stdout.flush()

            marker_pos = find_ncrush_marker(visible)
            key = read_key_pulsed(timeout=2.0, marker_pos=marker_pos, term_size=(term_cols, term_rows))
            if key is None or key == 'RESIZE':
                continue

            if key == 'CTRL_C':
                break

            # ==================================================================
            # LEVEL 2 KEY HANDLING (Bottom of drill-down: L1 reduced away)
            # ==================================================================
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

            # ==================================================================
            # LEVEL 1 KEY HANDLING (Inside Focused RAID or Focused Drive)
            # ==================================================================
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
                    if key in ('UP', 'k'):
                        sub_idx = (sub_idx - 1) % len(opts)
                    elif key in ('DOWN', 'j'):
                        sub_idx = (sub_idx + 1) % len(opts)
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
                    if key in ('UP', 'k'):
                        sub_idx = (sub_idx - 1) % len(sub_items)
                    elif key in ('DOWN', 'j'):
                        sub_idx = (sub_idx + 1) % len(sub_items)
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

            # ==================================================================
            # LEVEL 0 KEY HANDLING (Overview Table)
            # ==================================================================
            if key in ('q', 'Q', 'ESC'):
                break
            elif key in ('UP', 'k'):
                cursor_idx = (cursor_idx - 1) % len(items)
            elif key in ('DOWN', 'j'):
                cursor_idx = (cursor_idx + 1) % len(items)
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

def print_help():
    print(f"""{BOLD}{CYAN}mdamn{RESET} {GRAY}v{VERSION} — Linux MDADM & SMART TUI/CLI (ncrush UIUX Progressive Drill-Down){RESET}

Usage:
  mdamn [options]                Launch interactive arrow-key TUI (default in terminal)
  mdamn --static                 Print duf-style static table and exit (for cron / MOTD)

Options:
  -s, --static                   Static non-interactive output (auto-enabled when piped/cron)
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
    raids = get_raids()
    idx = sys.argv.index(arg_flag)
    if idx + 1 < len(sys.argv) and not sys.argv[idx + 1].startswith('-'):
        target = sys.argv[idx + 1]
        if not target.startswith('/dev/'):
            target = f'/dev/{target}'
        return [target]
    return raids


def main():
    if '--version' in sys.argv or '-v' in sys.argv:
        print(f"mdamn v{VERSION}")
        sys.exit(0)
    apply_ncrush_theme()
    if '--help' in sys.argv or '-h' in sys.argv:
        print_help()
        sys.exit(0)

    check_privileges()
    check_deps()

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
