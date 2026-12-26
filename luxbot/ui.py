from __future__ import annotations

"""ANSI-aware rounded box layout and interactive selector widgets for LuxBot CLI."""

import re
import shutil
import sys
import unicodedata
from contextlib import contextmanager
from typing import Iterator, Sequence

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")

BOLD = "\033[1m"
DIM = "\033[2m"
RESET = "\033[0m"

# Soft, readable terminal palette (works well on dark Windows Terminal / macOS / Linux)
CYAN = "\033[36m"
BRIGHT_CYAN = "\033[96m"
GREEN = "\033[92m"
YELLOW = "\033[93m"
RED = "\033[91m"
GRAY = "\033[90m"
WHITE = "\033[97m"


def enable_vt_mode() -> None:
    """Enable ANSI escape processing on Windows 10+ consoles."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        import ctypes.wintypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = ctypes.wintypes.HANDLE(kernel32.GetStdHandle(-11))
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)
    except Exception:
        pass


def clear_screen() -> None:
    if sys.stdout.isatty():
        sys.stdout.write("\033[2J\033[3J\033[H")
        sys.stdout.flush()


@contextmanager
def alt_screen() -> Iterator[None]:
    """Run interactive TUI inside an isolated alternate screen buffer (no terminal scrollback bleed)."""
    use_alt = bool(sys.stdin.isatty() and sys.stdout.isatty())
    if use_alt:
        enable_vt_mode()
        sys.stdout.write("\033[?1049h\033[2J\033[H")
        sys.stdout.flush()
    try:
        yield
    finally:
        if use_alt:
            sys.stdout.write("\033[?1049l")
            sys.stdout.flush()


def term_width(*, min_w: int = 66, max_w: int = 92) -> int:
    try:
        cols = shutil.get_terminal_size(fallback=(90, 30)).columns
    except Exception:
        cols = 90
    return max(min_w, min(max_w, cols - 2))


def strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text or "")


def visible_len(text: str) -> int:
    clean = unicodedata.normalize("NFC", strip_ansi(text))
    total = 0
    for ch in clean:
        if unicodedata.combining(ch):
            continue
        eaw = unicodedata.east_asian_width(ch)
        total += 2 if eaw in ("W", "F") else 1
    return total


def truncate_visible(text: str, max_len: int) -> str:
    """Truncate a possibly ANSI-styled string to fit within `max_len` terminal columns."""
    if max_len <= 0:
        return ""
    if visible_len(text) <= max_len:
        return text
    limit = max(1, max_len - 1)
    out: list[str] = []
    cur = 0
    i = 0
    n = len(text)
    has_ansi = False
    while i < n:
        if text[i] == "\x1b":
            m = _ANSI_RE.match(text, i)
            if m:
                out.append(m.group(0))
                has_ansi = True
                i = m.end()
                continue
        ch = text[i]
        i += 1
        w = 0 if unicodedata.combining(ch) else (2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1)
        if cur + w > limit:
            break
        out.append(ch)
        cur += w
    out.append("…")
    if has_ansi:
        out.append(RESET)
    return "".join(out)


def pad_line(text: str, inner_width: int) -> str:
    fitted = truncate_visible(text, inner_width)
    pad = max(0, inner_width - visible_len(fitted))
    return fitted + (" " * pad)


def split_left_right(left: str, right: str, inner_width: int) -> str:
    rw = visible_len(right)
    if rw + 2 >= inner_width:
        return pad_line(f"{left}  {right}", inner_width)
    left_fit = truncate_visible(left, inner_width - rw - 2)
    gap = max(2, inner_width - visible_len(left_fit) - rw)
    return left_fit + (" " * gap) + right


def render_box(
    lines: Sequence[str],
    *,
    title: str = "",
    width: int | None = None,
    border_color: str = GRAY,
    title_color: str = WHITE,
) -> str:
    """Render a clean rounded Unicode card with aligned left/right borders."""
    w = width if width is not None else term_width()
    inner = max(10, w - 4)  # "│ " + inner + " │"

    if title:
        t_clean = f" {title} "
        t_vis = visible_len(t_clean)
        rem = max(1, (w - 2) - 1 - t_vis)
        top = f"{border_color}╭─{RESET}{BOLD}{title_color}{t_clean}{RESET}{border_color}{'─' * rem}╮{RESET}"
    else:
        top = f"{border_color}╭{'─' * (w - 2)}╮{RESET}"

    body_rows = [
        f"{border_color}│{RESET} {pad_line(line, inner)} {border_color}│{RESET}"
        for line in lines
    ]
    bottom = f"{border_color}╰{'─' * (w - 2)}╯{RESET}"
    return "\n".join([top, *body_rows, bottom])


def render_divider(width: int | None = None, *, color: str = GRAY) -> str:
    w = width if width is not None else term_width()
    return f"{color}{'─' * w}{RESET}"


def pick_option(
    *,
    header_left: str,
    header_right: str = "",
    prompt_title: str,
    options: Sequence[tuple[str, str]],
    hint: str = "",
    default_index: int = 0,
) -> int:
    """Interactive arrow-key / number-key menu. Returns selected 0-based index."""
    idx = max(0, min(len(options) - 1, int(default_index)))

    if not sys.stdin.isatty() or not sys.stdout.isatty():
        print(f"\n{prompt_title}")
        for i, (label, desc) in enumerate(options, start=1):
            suffix = f"  — {desc}" if desc else ""
            print(f"  [{i}] {label}{suffix}")
        raw = input(f"  Select (1-{len(options)}) [{idx + 1}]: ").strip()
        if raw.isdigit():
            v = int(raw) - 1
            if 0 <= v < len(options):
                return v
        return idx

    def _paint() -> None:
        clear_screen()
        w = min(74, term_width())
        inner = w - 4
        rows: list[str] = [
            split_left_right(header_left, header_right, inner),
            f"{GRAY}{'─' * inner}{RESET}",
            "",
            f"  {BOLD}{WHITE}{prompt_title}{RESET}",
            "",
        ]
        for i, (label, desc) in enumerate(options):
            num = i + 1
            if i == idx:
                line = f"  {BRIGHT_CYAN}{BOLD}❯ [{num}]  {label}{RESET}"
                if desc:
                    line += f"  {GRAY}· {desc}{RESET}"
            else:
                line = f"    {GRAY}[{num}]{RESET}  {label}"
                if desc:
                    line += f"  {DIM}{desc}{RESET}"
            rows.append(line)
        rows.append("")
        if hint:
            rows.append(f"  {DIM}{hint}{RESET}")
        print()
        print(render_box(rows, width=w, border_color=CYAN))

    if sys.platform == "win32":
        import msvcrt

        while True:
            _paint()
            ch = msvcrt.getwch()
            if ch in ("\x00", "\xe0"):
                code = msvcrt.getwch()
                if code == "H":  # Up
                    idx = (idx - 1) % len(options)
                elif code == "P":  # Down
                    idx = (idx + 1) % len(options)
                continue
            if ch in ("\r", "\n"):
                return idx
            if ch == "\x03":
                raise KeyboardInterrupt
            if ch.isdigit():
                v = int(ch) - 1
                if 0 <= v < len(options):
                    return v
    else:
        import os
        import select
        import termios
        import tty

        fd = sys.stdin.fileno()
        old = termios.tcgetattr(fd)
        try:
            tty.setraw(fd)
            while True:
                _paint()
                r, _, _ = select.select([fd], [], [], None)
                if not r:
                    continue
                ch = os.read(fd, 1)
                if ch in (b"\r", b"\n"):
                    return idx
                if ch == b"\x03":
                    raise KeyboardInterrupt
                if ch == b"\x1b":
                    seq = b""
                    if select.select([fd], [], [], 0.05)[0]:
                        seq += os.read(fd, 1)
                    if select.select([fd], [], [], 0.05)[0]:
                        seq += os.read(fd, 1)
                    if seq == b"[A":
                        idx = (idx - 1) % len(options)
                    elif seq == b"[B":
                        idx = (idx + 1) % len(options)
                    continue
                if ch.isdigit():
                    v = int(ch.decode("ascii")) - 1
                    if 0 <= v < len(options):
                        return v
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)
