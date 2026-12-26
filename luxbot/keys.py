from __future__ import annotations

"""Cross-platform terminal line reader with filterable arrow-key `/` command palette."""

import os
import sys
from typing import Callable, Sequence

SlashItem = tuple[str, str]
SlashRenderFn = Callable[[Sequence[SlashItem], int, str], str]
PaletteStateFn = Callable[[bool], None]
RedrawFn = Callable[[], None]


def filter_slash_items(items: Sequence[SlashItem], typed: str) -> list[SlashItem]:
    """Filter slash commands by prefix first, then substring match."""
    raw = (typed or "").strip()
    if not raw.startswith("/"):
        return []
    if " " in raw:
        return []
    q = raw[1:].lower()
    if not q:
        return list(items)
    prefix: list[SlashItem] = []
    sub: list[SlashItem] = []
    for cmd, desc in items:
        name = cmd.lstrip("/").lower()
        if name.startswith(q):
            prefix.append((cmd, desc))
        elif q in name or q in desc.lower():
            sub.append((cmd, desc))
    return prefix if prefix else sub


def _ansi_ok() -> bool:
    return bool(sys.stdout.isatty())


def _paint_overlay(
    prompt: str,
    typed: str,
    box_text: str,
    prev_rows: int,
    on_hide_redraw: RedrawFn | None,
) -> int:
    text = box_text.rstrip("\n")
    lines = text.split("\n") if text else []
    n = len(lines)
    if prev_rows > n and callable(on_hide_redraw):
        on_hide_redraw()
    if n > 0:
        sys.stdout.write(f"\r\033[{n}A")
        for line in lines:
            sys.stdout.write("\r\033[2K" + line + "\r\n")
    sys.stdout.write("\r\033[2K" + prompt + typed)
    sys.stdout.flush()
    return n


def _close_overlay(
    prompt: str,
    typed: str,
    prev_rows: int,
    on_hide_redraw: RedrawFn | None,
) -> None:
    if callable(on_hide_redraw):
        on_hide_redraw()
        sys.stdout.write(prompt + typed)
        sys.stdout.flush()
        return
    sys.stdout.write("\r\033[2K")
    for _ in range(max(0, prev_rows)):
        sys.stdout.write("\033[1A\033[2K")
    sys.stdout.write("\r" + prompt + typed)
    sys.stdout.flush()


class _PaletteController:
    def __init__(
        self,
        *,
        prompt: str,
        slash_items: Sequence[SlashItem],
        render_box_fn: SlashRenderFn | None,
        on_palette_state: PaletteStateFn | None,
        on_hide_redraw: RedrawFn | None,
    ) -> None:
        self.prompt = prompt
        self.items = list(slash_items)
        self.render_box_fn = render_box_fn
        self.on_palette_state = on_palette_state
        self.on_hide_redraw = on_hide_redraw
        self.open = False
        self.prev_rows = 0
        self.matches: list[SlashItem] = []
        self.sel = 0

    def _set_open(self, flag: bool) -> None:
        if self.open != flag:
            self.open = flag
            if self.on_palette_state:
                self.on_palette_state(flag)

    def sync(self, typed: str, *, reset_sel: bool = True) -> None:
        if not self.items or not self.render_box_fn or not _ansi_ok():
            return
        should_open = typed.startswith("/") and (" " not in typed)
        if not should_open:
            if self.open:
                prev = self.prev_rows
                self.prev_rows = 0
                self.matches = []
                self.sel = 0
                self._set_open(False)
                _close_overlay(self.prompt, typed, prev, self.on_hide_redraw)
            return

        self.matches = filter_slash_items(self.items, typed)
        if reset_sel or self.sel >= len(self.matches):
            self.sel = 0
        self._set_open(True)
        box = self.render_box_fn(self.matches, self.sel, typed)
        self.prev_rows = _paint_overlay(
            self.prompt, typed, box, self.prev_rows, self.on_hide_redraw
        )

    def move(self, delta: int, typed: str) -> None:
        if not self.open or not self.matches or not self.render_box_fn:
            return
        self.sel = (self.sel + delta) % len(self.matches)
        box = self.render_box_fn(self.matches, self.sel, typed)
        self.prev_rows = _paint_overlay(
            self.prompt, typed, box, self.prev_rows, self.on_hide_redraw
        )

    def selected_command(self) -> str | None:
        if self.open and self.matches and 0 <= self.sel < len(self.matches):
            return self.matches[self.sel][0]
        return None

    def dismiss(self, typed: str = "") -> None:
        if self.open:
            prev = self.prev_rows
            self.prev_rows = 0
            self.matches = []
            self.sel = 0
            self._set_open(False)
            _close_overlay(self.prompt, typed, prev, self.on_hide_redraw)


def _read_unix(
    prompt: str,
    *,
    slash_items: Sequence[SlashItem] = (),
    render_box_fn: SlashRenderFn | None = None,
    on_palette_state: PaletteStateFn | None = None,
    on_hide_redraw: RedrawFn | None = None,
) -> str:
    import select
    import termios
    import tty

    sys.stdout.write(prompt)
    sys.stdout.flush()
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    buf = bytearray()
    pal = _PaletteController(
        prompt=prompt,
        slash_items=slash_items,
        render_box_fn=render_box_fn,
        on_palette_state=on_palette_state,
        on_hide_redraw=on_hide_redraw,
    )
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
                seq = b""
                if select.select([fd], [], [], 0.04)[0]:
                    seq += os.read(fd, 1)
                if seq == b"[" and select.select([fd], [], [], 0.04)[0]:
                    seq += os.read(fd, 1)
                if seq == b"[A" and pal.open:
                    pal.move(-1, buf.decode("utf-8", errors="replace"))
                    continue
                if seq == b"[B" and pal.open:
                    pal.move(1, buf.decode("utf-8", errors="replace"))
                    continue
                if not seq and pal.open:
                    buf.clear()
                    pal.dismiss("")
                continue
            if ch == b"\t":
                chosen = pal.selected_command()
                if chosen:
                    filled = chosen + " "
                    buf = bytearray(filled.encode("utf-8"))
                    pal.dismiss(filled)
                continue
            if ch in (b"\r", b"\n"):
                chosen = pal.selected_command()
                typed = buf.decode("utf-8", errors="replace")
                pal._set_open(False)
                sys.stdout.write("\r\n")
                sys.stdout.flush()
                return chosen if chosen else typed
            if ch == b"\x03":
                pal._set_open(False)
                sys.stdout.write("\r\n")
                sys.stdout.flush()
                raise KeyboardInterrupt
            if ch == b"\x04":
                pal._set_open(False)
                sys.stdout.write("\r\n")
                sys.stdout.flush()
                raise EOFError
            if ch in (b"\x7f", b"\x08"):
                if not buf:
                    continue
                # Pop one UTF-8 character safely
                text = buf.decode("utf-8", errors="replace")[:-1]
                buf = bytearray(text.encode("utf-8"))
                if pal.open:
                    pal.sync(text, reset_sel=True)
                else:
                    sys.stdout.write("\b \b")
                    sys.stdout.flush()
                continue
            if 32 <= ch[0] < 127:
                buf.extend(ch)
                text = buf.decode("utf-8", errors="replace")
                if text.startswith("/"):
                    was_open = pal.open
                    pal.sync(text, reset_sel=True)
                    if not pal.open and not was_open:
                        sys.stdout.write(ch.decode("ascii"))
                        sys.stdout.flush()
                else:
                    sys.stdout.write(ch.decode("ascii"))
                    sys.stdout.flush()
    finally:
        pal._set_open(False)
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


def _read_windows(
    prompt: str,
    *,
    slash_items: Sequence[SlashItem] = (),
    render_box_fn: SlashRenderFn | None = None,
    on_palette_state: PaletteStateFn | None = None,
    on_hide_redraw: RedrawFn | None = None,
) -> str:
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
    buf: list[str] = []
    pal = _PaletteController(
        prompt=prompt,
        slash_items=slash_items,
        render_box_fn=render_box_fn,
        on_palette_state=on_palette_state,
        on_hide_redraw=on_hide_redraw,
    )
    try:
        while True:
            ch = msvcrt.getwch()
            if ch in ("\x00", "\xe0"):
                code = msvcrt.getwch()
                if code == "H" and pal.open:  # Up arrow
                    pal.move(-1, "".join(buf))
                elif code == "P" and pal.open:  # Down arrow
                    pal.move(1, "".join(buf))
                continue
            if ch == "\t":
                chosen = pal.selected_command()
                if chosen:
                    filled = chosen + " "
                    buf = list(filled)
                    pal.dismiss(filled)
                continue
            if ch in ("\r", "\n"):
                chosen = pal.selected_command()
                typed = "".join(buf)
                pal._set_open(False)
                sys.stdout.write("\r\n")
                sys.stdout.flush()
                return chosen if chosen else typed
            if ch == "\x03":
                pal._set_open(False)
                sys.stdout.write("\r\n")
                sys.stdout.flush()
                raise KeyboardInterrupt
            if ch == "\x1b":
                if pal.open:
                    buf.clear()
                    pal.dismiss("")
                continue
            if ch == "\x08":
                if not buf:
                    continue
                buf.pop()
                text = "".join(buf)
                if pal.open:
                    pal.sync(text, reset_sel=True)
                else:
                    sys.stdout.write("\b \b")
                    sys.stdout.flush()
                continue
            if ch.isprintable():
                buf.append(ch)
                text = "".join(buf)
                if text.startswith("/"):
                    was_open = pal.open
                    pal.sync(text, reset_sel=True)
                    if not pal.open and not was_open:
                        sys.stdout.write(ch)
                        sys.stdout.flush()
                else:
                    sys.stdout.write(ch)
                    sys.stdout.flush()
    finally:
        pal._set_open(False)


def _read_win32_clipboard() -> str:
    """Read UTF-16 text from Windows clipboard when legacy console sends Ctrl+V (0x16)."""
    if sys.platform != "win32":
        return ""
    try:
        import ctypes

        CF_UNICODETEXT = 13
        user32 = ctypes.windll.user32  # type: ignore[attr-defined]
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        user32.GetClipboardData.restype = ctypes.c_void_p
        kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalLock.restype = ctypes.c_void_p
        kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
        if not user32.OpenClipboard(0):
            return ""
        try:
            handle = user32.GetClipboardData(CF_UNICODETEXT)
            if not handle:
                return ""
            ptr = kernel32.GlobalLock(handle)
            if not ptr:
                return ""
            try:
                text = ctypes.wstring_at(ptr)
                return str(text or "")
            finally:
                kernel32.GlobalUnlock(handle)
        finally:
            user32.CloseClipboard()
    except Exception:
        return ""


def format_secret_mask(length: int, *, max_dots: int = 36) -> str:
    """Visual mask with character count so user immediately sees paste succeeded."""
    n = max(0, int(length))
    if n == 0:
        return ""
    dots = ("•" * min(n, max_dots)) + ("…" if n > max_dots else "")
    return f"{dots}  ({n})"


def _paint_secret_line(prompt: str, length: int) -> None:
    mask = format_secret_mask(length)
    sys.stdout.write(f"\r\033[2K{prompt}{mask}")
    sys.stdout.flush()


def read_prompt(prompt: str = "", *, default: str = "") -> str | None:
    """Read a single line with Ctrl+V paste and Esc-to-cancel (returns None on Esc)."""
    suffix = f" [{default}]" if default != "" else ""
    full_prompt = f"  {prompt}{suffix}: "
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        val = input(full_prompt).strip()
        return val if val != "" else default

    if sys.platform == "win32":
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

        sys.stdout.write(full_prompt)
        sys.stdout.flush()
        buf: list[str] = []
        while True:
            ch = msvcrt.getwch()
            if ch in ("\x00", "\xe0"):
                msvcrt.getwch()
                continue
            if ch in ("\r", "\n"):
                sys.stdout.write("\r\n")
                sys.stdout.flush()
                val = "".join(buf).strip()
                return val if val != "" else default
            if ch == "\x03":
                sys.stdout.write("\r\n")
                sys.stdout.flush()
                raise KeyboardInterrupt
            if ch == "\x1b":
                sys.stdout.write("\r\n")
                sys.stdout.flush()
                return None
            if ch == "\x15":
                buf.clear()
                sys.stdout.write(f"\r\033[2K{full_prompt}")
                sys.stdout.flush()
                continue
            if ch == "\x16":
                pasted = _read_win32_clipboard().replace("\r", "").replace("\n", "")
                if pasted:
                    clean = [c for c in pasted if c.isprintable()]
                    buf.extend(clean)
                    sys.stdout.write("".join(clean))
                    sys.stdout.flush()
                continue
            if ch == "\x08":
                if buf:
                    buf.pop()
                    sys.stdout.write("\b \b")
                    sys.stdout.flush()
                continue
            if ch.isprintable():
                buf.append(ch)
                chunk = [ch]
                while msvcrt.kbhit():
                    nxt = msvcrt.getwch()
                    if nxt in ("\r", "\n"):
                        sys.stdout.write("".join(chunk) + "\r\n")
                        sys.stdout.flush()
                        val = "".join(buf).strip()
                        return val if val != "" else default
                    if nxt in ("\x00", "\xe0"):
                        if msvcrt.kbhit():
                            msvcrt.getwch()
                        continue
                    if nxt.isprintable():
                        buf.append(nxt)
                        chunk.append(nxt)
                sys.stdout.write("".join(chunk))
                sys.stdout.flush()
    else:
        import select
        import termios
        import tty

        sys.stdout.write(full_prompt)
        sys.stdout.flush()
        fd = sys.stdin.fileno()
        old = termios.tcgetattr(fd)
        buf_b = bytearray()
        try:
            tty.setraw(fd)
            while True:
                r, _, _ = select.select([fd], [], [], None)
                if not r:
                    continue
                ch_b = os.read(fd, 1)
                if not ch_b:
                    val = buf_b.decode("utf-8", errors="replace").strip()
                    return val if val != "" else default
                if ch_b in (b"\r", b"\n"):
                    sys.stdout.write("\r\n")
                    sys.stdout.flush()
                    val = buf_b.decode("utf-8", errors="replace").strip()
                    return val if val != "" else default
                if ch_b == b"\x03":
                    sys.stdout.write("\r\n")
                    sys.stdout.flush()
                    raise KeyboardInterrupt
                if ch_b == b"\x1b":
                    seq = b""
                    while select.select([fd], [], [], 0.02)[0]:
                        seq += os.read(fd, 1)
                        if seq.endswith(b"~") or len(seq) >= 6:
                            break
                    if not seq:
                        sys.stdout.write("\r\n")
                        sys.stdout.flush()
                        return None
                    continue
                if ch_b == b"\x15":
                    buf_b.clear()
                    sys.stdout.write(f"\r\033[2K{full_prompt}")
                    sys.stdout.flush()
                    continue
                if ch_b in (b"\x7f", b"\x08"):
                    if buf_b:
                        txt = buf_b.decode("utf-8", errors="replace")[:-1]
                        buf_b = bytearray(txt.encode("utf-8"))
                        sys.stdout.write(f"\r\033[2K{full_prompt}{txt}")
                        sys.stdout.flush()
                    continue
                if ch_b[0] >= 32:
                    buf_b.extend(ch_b)
                    sys.stdout.write(ch_b.decode("utf-8", errors="replace"))
                    sys.stdout.flush()
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)


def read_secret(prompt: str = "") -> str | None:
    """Read a secret string interactively while displaying masked bullets + length.

    Returns None when canceled via Esc; returns '' when Enter pressed on empty input.
    """
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        import getpass

        return getpass.getpass(prompt).strip()

    if sys.platform == "win32":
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
        buf: list[str] = []
        while True:
            ch = msvcrt.getwch()
            if ch in ("\x00", "\xe0"):
                msvcrt.getwch()
                continue
            if ch in ("\r", "\n"):
                sys.stdout.write("\r\n")
                sys.stdout.flush()
                return "".join(buf).strip()
            if ch == "\x03":
                sys.stdout.write("\r\n")
                sys.stdout.flush()
                raise KeyboardInterrupt
            if ch == "\x1b":  # Esc -> cancel
                buf.clear()
                _paint_secret_line(prompt, 0)
                sys.stdout.write("\r\n")
                sys.stdout.flush()
                return None
            if ch == "\x15":  # Ctrl+U -> clear input
                buf.clear()
                _paint_secret_line(prompt, 0)
                continue
            if ch == "\x16":  # Ctrl+V in legacy conhost -> read Win32 clipboard
                pasted = _read_win32_clipboard().replace("\r", "").replace("\n", "")
                if pasted:
                    buf.extend(c for c in pasted if c.isprintable())
                    _paint_secret_line(prompt, len(buf))
                continue
            if ch == "\x08":  # Backspace
                if buf:
                    buf.pop()
                    _paint_secret_line(prompt, len(buf))
                continue
            if ch.isprintable():
                buf.append(ch)
                # Drain buffered paste characters before repainting for instant paste feel
                while msvcrt.kbhit():
                    nxt = msvcrt.getwch()
                    if nxt in ("\r", "\n"):
                        _paint_secret_line(prompt, len(buf))
                        sys.stdout.write("\r\n")
                        sys.stdout.flush()
                        return "".join(buf).strip()
                    if nxt in ("\x00", "\xe0"):
                        if msvcrt.kbhit():
                            msvcrt.getwch()
                        continue
                    if nxt.isprintable():
                        buf.append(nxt)
                _paint_secret_line(prompt, len(buf))
    else:
        import select
        import termios
        import tty

        sys.stdout.write(prompt)
        sys.stdout.flush()
        fd = sys.stdin.fileno()
        old = termios.tcgetattr(fd)
        buf_u: list[str] = []
        try:
            tty.setraw(fd)
            while True:
                r, _, _ = select.select([fd], [], [], None)
                if not r:
                    continue
                ch_b = os.read(fd, 1)
                if not ch_b:
                    return "".join(buf_u).strip()
                if ch_b in (b"\r", b"\n"):
                    sys.stdout.write("\r\n")
                    sys.stdout.flush()
                    return "".join(buf_u).strip()
                if ch_b == b"\x03":
                    sys.stdout.write("\r\n")
                    sys.stdout.flush()
                    raise KeyboardInterrupt
                if ch_b == b"\x04":
                    sys.stdout.write("\r\n")
                    sys.stdout.flush()
                    raise EOFError
                if ch_b == b"\x15":  # Ctrl+U
                    buf_u.clear()
                    _paint_secret_line(prompt, 0)
                    continue
                if ch_b == b"\x1b":
                    # Consume escape sequence (e.g. bracketed paste \x1b[200~ / \x1b[201~)
                    seq = b""
                    while select.select([fd], [], [], 0.02)[0]:
                        seq += os.read(fd, 1)
                        if seq.endswith(b"~") or len(seq) >= 6:
                            break
                    if not seq:  # Bare Esc -> cancel
                        buf_u.clear()
                        _paint_secret_line(prompt, 0)
                        sys.stdout.write("\r\n")
                        sys.stdout.flush()
                        return None
                    continue
                if ch_b in (b"\x7f", b"\x08"):
                    if buf_u:
                        buf_u.pop()
                        _paint_secret_line(prompt, len(buf_u))
                    continue
                if 32 <= ch_b[0] < 127:
                    buf_u.append(ch_b.decode("ascii"))
                    _paint_secret_line(prompt, len(buf_u))
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)


def read_line(
    prompt: str = "",
    *,
    slash_items: Sequence[SlashItem] = (),
    render_box_fn: SlashRenderFn | None = None,
    on_palette_state: PaletteStateFn | None = None,
    on_hide_redraw: RedrawFn | None = None,
) -> str:
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        return input(prompt).strip()
    try:
        if sys.platform == "win32":
            return _read_windows(
                prompt,
                slash_items=slash_items,
                render_box_fn=render_box_fn,
                on_palette_state=on_palette_state,
                on_hide_redraw=on_hide_redraw,
            ).strip()
        return _read_unix(
            prompt,
            slash_items=slash_items,
            render_box_fn=render_box_fn,
            on_palette_state=on_palette_state,
            on_hide_redraw=on_hide_redraw,
        ).strip()
    except (KeyboardInterrupt, EOFError):
        raise
    except Exception:
        return input(prompt).strip()
