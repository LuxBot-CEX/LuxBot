from __future__ import annotations

"""Cross-platform terminal line reader with interactive `/` command palette."""

import os
import sys
from typing import Callable

SlashFn = Callable[[], str]


def _ansi_ok() -> bool:
    return bool(sys.stdout.isatty())


def _show_palette(prompt: str, palette: str) -> int:
    text = palette.rstrip("\n")
    lines = text.split("\n") if text else []
    sys.stdout.write("\r\033[2K")
    if text:
        sys.stdout.write(text + "\r\n")
    sys.stdout.write(prompt + "/")
    sys.stdout.flush()
    return len(lines)


def _hide_palette(prompt: str, palette_rows: int) -> None:
    sys.stdout.write("\r\033[2K")
    for _ in range(max(0, palette_rows)):
        sys.stdout.write("\033[1A\033[2K")
    sys.stdout.write("\r" + prompt)
    sys.stdout.flush()


def _read_unix(prompt: str, *, on_slash: SlashFn | None = None) -> str:
    import select
    import termios
    import tty

    sys.stdout.write(prompt)
    sys.stdout.flush()
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    buf = bytearray()
    slash_shown = False
    palette_rows = 0
    try:
        tty.setraw(fd)
        while True:
            r, _, _ = select.select([fd], [], [], None)
            if not r:
                continue
            ch = os.read(fd, 1)
            if not ch:
                return ""
            if ch == b"\x1b":
                if slash_shown and _ansi_ok():
                    _hide_palette(prompt, palette_rows)
                    buf.clear()
                    slash_shown = False
                    palette_rows = 0
                continue
            if ch in (b"\r", b"\n"):
                sys.stdout.write("\r\n")
                sys.stdout.flush()
                return buf.decode("utf-8", errors="replace")
            if ch == b"\x03":
                sys.stdout.write("\r\n")
                sys.stdout.flush()
                raise KeyboardInterrupt
            if ch == b"\x04":
                sys.stdout.write("\r\n")
                sys.stdout.flush()
                raise EOFError
            if ch in (b"\x7f", b"\x08"):
                if not buf:
                    continue
                buf.pop()
                sys.stdout.write("\b \b")
                sys.stdout.flush()
                if slash_shown and not buf:
                    if _ansi_ok():
                        _hide_palette(prompt, palette_rows)
                    slash_shown = False
                    palette_rows = 0
                continue
            if 32 <= ch[0] < 127:
                if not buf and ch == b"/" and on_slash and not slash_shown and _ansi_ok():
                    palette_rows = _show_palette(prompt, on_slash() or "")
                    slash_shown = True
                    buf.extend(ch)
                    continue
                buf.extend(ch)
                sys.stdout.write(ch.decode("ascii"))
                sys.stdout.flush()
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


def _read_windows(prompt: str, *, on_slash: SlashFn | None = None) -> str:
    import msvcrt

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

    sys.stdout.write(prompt)
    sys.stdout.flush()
    buf = bytearray()
    slash_shown = False
    palette_rows = 0
    while True:
        ch = msvcrt.getwch()
        if ch in ("\x00", "\xe0"):
            msvcrt.getwch()
            continue
        if ch in ("\r", "\n"):
            sys.stdout.write("\r\n")
            sys.stdout.flush()
            return buf.decode("utf-8", errors="replace")
        if ch == "\x03":
            sys.stdout.write("\r\n")
            sys.stdout.flush()
            raise KeyboardInterrupt
        if ch == "\x1b" and slash_shown:
            if _ansi_ok():
                _hide_palette(prompt, palette_rows)
            buf.clear()
            slash_shown = False
            palette_rows = 0
            continue
        if ch == "\x08":
            if not buf:
                continue
            buf.pop()
            sys.stdout.write("\b \b")
            sys.stdout.flush()
            if slash_shown and not buf:
                if _ansi_ok():
                    _hide_palette(prompt, palette_rows)
                slash_shown = False
                palette_rows = 0
            continue
        if ch.isprintable():
            if not buf and ch == "/" and on_slash and not slash_shown and _ansi_ok():
                palette_rows = _show_palette(prompt, on_slash() or "")
                slash_shown = True
                buf.extend(b"/")
                continue
            buf.extend(ch.encode("utf-8"))
            sys.stdout.write(ch)
            sys.stdout.flush()


def read_line(prompt: str = "", *, on_slash: SlashFn | None = None) -> str:
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        return input(prompt).strip()
    try:
        if sys.platform == "win32":
            return _read_windows(prompt, on_slash=on_slash).strip()
        return _read_unix(prompt, on_slash=on_slash).strip()
    except (KeyboardInterrupt, EOFError):
        raise
    except Exception:
        return input(prompt).strip()
