"""Interactive TUI components using stdlib curses."""

from __future__ import annotations

import contextlib
import os
import sys
from typing import Any

curses: Any
try:
    import curses

    _CURSES_AVAILABLE = True
except ImportError:
    curses = None
    _CURSES_AVAILABLE = False


def is_interactive() -> bool:
    """Check if we should run in interactive mode.

    Mirrors the bash ui_is_interactive() logic: [ -t 1 ] checks stdout TTY.
    Also checks stdin and env override for robustness.
    """
    if not _CURSES_AVAILABLE:
        return False
    explicit = os.environ.get("OOOCONF_INTERACTIVE", "")
    if explicit == "0":
        return False
    if explicit == "1":
        return True

    # bash uses [ -t 1 ] which checks stdout fd 1.
    if hasattr(sys.stdout, "fileno") and os.isatty(sys.stdout.fileno()):
        return True
    # Fallback: stdin TTY for direct terminal prompts with redirected stdout.
    return bool(hasattr(sys.stdin, "isatty") and sys.stdin.isatty())


# Terminals send arrows and navigation keys either as SS3 (\x1bOA) or CSI
# (\x1b[A, \x1b[5~) sequences. ncurses' keypad decoding only knows the terminfo
# spellings, which can leave sequences arriving as a bare ESC and cancelling
# the dialog. Decode common CSI/SS3 sequences here.
_ARROW_FINALS = {"A": "KEY_UP", "B": "KEY_DOWN", "C": "KEY_RIGHT", "D": "KEY_LEFT"}
_CSI_FINALS = {
    **_ARROW_FINALS,
    "H": "KEY_HOME",
    "F": "KEY_END",
    "Z": "KEY_BTAB",
}
_CSI_TILDE_KEYS = {
    "1": "KEY_HOME",
    "3": "KEY_DC",
    "4": "KEY_END",
    "5": "KEY_PPAGE",
    "6": "KEY_NPAGE",
    "7": "KEY_HOME",
    "8": "KEY_END",
}


def _arrow_key(final: int) -> int | None:
    if not _CURSES_AVAILABLE:
        return None
    name = _ARROW_FINALS.get(chr(final) if 0 <= final < 0x110000 else "")
    return getattr(curses, name, None) if name else None


def _csi_key(final: int) -> int | None:
    if not _CURSES_AVAILABLE:
        return None
    name = _CSI_FINALS.get(chr(final) if 0 <= final < 0x110000 else "")
    return getattr(curses, name, None) if name else None


def _read_key(win: curses.window) -> int:
    """Read one key, decoding CSI/SS3 arrow and navigation sequences."""
    key = win.getch()
    if key != 27:
        return key
    prefix = win.getch()
    if prefix not in (ord("["), ord("O")):
        return 27
    third = win.getch()
    decoded = _csi_key(third)
    if decoded is not None:
        return decoded
    if prefix == ord("[") and 0 <= third < 0x110000 and chr(third) in _CSI_TILDE_KEYS:
        tilde = win.getch()
        if tilde == ord("~") and _CURSES_AVAILABLE:
            name = _CSI_TILDE_KEYS[chr(third)]
            code = getattr(curses, name, None)
            if isinstance(code, int):
                return code
    return 27


def _use_nerd_glyphs() -> bool:
    if os.environ.get("OOOCONF_ASCII") == "1":
        return False
    encoding = (getattr(sys.stdout, "encoding", None) or "").lower()
    return "utf" in encoding


def _safe_addstr(win: Any, y: int, x: int, text: str, attr: int = 0) -> None:
    if not text:
        return
    with contextlib.suppress(curses.error, OSError):
        win.addstr(y, x, text, attr)


def interactive_select(
    items: list[str],
    title: str = "Select items",
    instructions: str = "SPACE toggle  ENTER confirm  A all  N none  Q quit",
) -> list[str] | None:
    """Interactive curses selector. Returns selected items or None if cancelled."""
    if not items or not is_interactive():
        return None
    if not _CURSES_AVAILABLE:
        return None
    try:
        return _curses_select(items, title, instructions)
    except (curses.error, OSError):
        return None


def _curses_select(
    items: list[str],
    title: str,
    instructions: str,
) -> list[str] | None:
    """Curses-based interactive selector."""
    stdscr = curses.initscr()
    curses.noecho()
    curses.cbreak()
    curses.start_color()
    with contextlib.suppress(Exception):
        curses.set_escdelay(25)
    with contextlib.suppress(Exception):
        curses.curs_set(0)
    stdscr.keypad(True)

    try:
        selected: set[int] = set()
        cursor = 0
        offset = 0
        max_h = max(5, getattr(curses, "LINES", 24) - 2)
        max_w = max(16, getattr(curses, "COLS", 80) - 2)
        height = min(max_h, len(items) + 6)
        desired_w = max(max(len(t) for t in items) + 10, len(instructions) + 4, len(title) + 14)
        width = min(max_w, desired_w)

        win = curses.newwin(
            height,
            width,
            max(0, (getattr(curses, "LINES", 24) - height) // 2),
            max(0, (getattr(curses, "COLS", 80) - width) // 2),
        )
        # Keypad mode is per window: without this the window decodes arrow keys
        # as a lone ESC and the picker treats it as a cancel.
        win.keypad(True)
        win.timeout(100)

        key_ppage = getattr(curses, "KEY_PPAGE", -2)
        key_npage = getattr(curses, "KEY_NPAGE", -2)
        key_home = getattr(curses, "KEY_HOME", -2)
        key_end = getattr(curses, "KEY_END", -2)
        nerd = _use_nerd_glyphs()
        pointer = "\uf105" if nerd else ">"
        up_mark = "\uf062" if nerd else "^"
        down_mark = "\uf063" if nerd else "v"
        checked_box = "\uf14a" if nerd else "[x]"
        unchecked_box = "\uf096" if nerd else "[ ]"
        title_prefix = "\uf0ca " if nerd else ""

        while True:
            win.clear()
            win.border()

            # Title with selection count
            badge = f" {title_prefix}{title} ({len(selected)}/{len(items)}) "
            _safe_addstr(win, 0, 2, badge[: max(0, width - 4)], curses.A_REVERSE | curses.A_BOLD)

            # Items (scrolling viewport keeps long lists fully reachable)
            visible = max(1, height - 4)
            if cursor < offset:
                offset = cursor
            elif cursor >= offset + visible:
                offset = cursor - visible + 1
            if offset > 0:
                _safe_addstr(win, 1, max(1, width - 3), up_mark, curses.A_DIM)
            if offset + visible < len(items):
                _safe_addstr(win, max(1, height - 3), max(1, width - 3), down_mark, curses.A_DIM)
            for slot, i in enumerate(range(offset, min(len(items), offset + visible))):
                y = slot + 2
                prefix = checked_box if i in selected else unchecked_box
                marker = pointer if cursor == i else " "
                attr = curses.A_REVERSE | curses.A_BOLD if cursor == i else curses.A_NORMAL
                text = f"{marker} {prefix} {items[i]}" if nerd else f"{marker}{prefix} {items[i]}"
                _safe_addstr(win, y, 2, text[: max(0, width - 4)], attr)

            # Instructions
            instr_y = height - 2
            _safe_addstr(win, instr_y, 2, instructions[: max(0, width - 4)], curses.A_DIM)

            win.refresh()

            try:
                key = _read_key(win)
            except curses.error:
                key = -1

            if key in (curses.KEY_UP, ord("k")):
                cursor = max(0, cursor - 1)
            elif key in (curses.KEY_DOWN, ord("j")):
                cursor = min(len(items) - 1, cursor + 1)
            elif key == key_ppage:
                cursor = max(0, cursor - visible)
            elif key == key_npage:
                cursor = min(len(items) - 1, cursor + visible)
            elif key in (key_home, ord("g")):
                cursor = 0
            elif key in (key_end, ord("G")):
                cursor = len(items) - 1
            elif key in (curses.KEY_LEFT, ord("h")):
                selected.discard(cursor)
            elif key in (curses.KEY_RIGHT, ord("l"), ord(" ")):
                if cursor in selected:
                    selected.discard(cursor)
                else:
                    selected.add(cursor)
            elif key in (ord("\n"), ord("\r")):
                return sorted(items[i] for i in selected) or None
            elif key in (ord("a"), ord("A")):
                selected = set(range(len(items)))
            elif key in (ord("n"), ord("N")):
                selected = set()
            elif key in (ord("q"), ord("Q"), 27):
                return None

        return None
    finally:
        curses.nocbreak()
        stdscr.keypad(False)
        curses.echo()
        curses.endwin()


def confirm(prompt: str, default: bool = False) -> bool | None:
    """Ask yes/no confirmation. Returns None if cancelled."""
    if not _CURSES_AVAILABLE:
        return None
    try:
        return _curses_confirm(prompt, default)
    except (curses.error, OSError):
        return None


def _curses_confirm(prompt: str, default: bool) -> bool | None:
    """Curses-based yes/no confirmation dialog."""
    stdscr = curses.initscr()
    curses.noecho()
    curses.cbreak()
    with contextlib.suppress(Exception):
        curses.set_escdelay(25)
    with contextlib.suppress(Exception):
        curses.curs_set(0)
    stdscr.keypad(True)
    stdscr.timeout(-1)

    try:
        max_w = max(24, getattr(curses, "COLS", 80) - 2)
        width = min(max_w, max(len(prompt) + 10, 40))
        height = min(max(6, getattr(curses, "LINES", 24) - 2), 7)
        win = curses.newwin(
            height,
            width,
            max(0, (getattr(curses, "LINES", 24) - height) // 2),
            max(0, (getattr(curses, "COLS", 80) - width) // 2),
        )
        win.keypad(True)
        win.timeout(100)

        nerd = _use_nerd_glyphs()
        confirm_title = " \uf059 Confirm " if nerd else " Confirm "
        yes_label = "[ \uf00c Yes ]" if nerd else "[ Yes ]"
        no_label = "[ \uf057 No ]" if nerd else "[  No  ]"

        choice = -1
        while choice == -1:
            win.clear()
            win.border()
            _safe_addstr(win, 0, 2, confirm_title, curses.A_REVERSE | curses.A_BOLD)
            _safe_addstr(win, 2, 4, prompt[: max(0, width - 8)])
            yes_attr = curses.A_REVERSE | curses.A_BOLD if default else curses.A_NORMAL
            no_attr = curses.A_NORMAL if default else curses.A_REVERSE | curses.A_BOLD
            _safe_addstr(win, 4, max(2, width // 2 - 11), yes_label, yes_attr)
            _safe_addstr(win, 4, max(12, width // 2 + 2), no_label, no_attr)
            win.refresh()

            try:
                key = _read_key(win)
            except curses.error:
                key = -1

            if key in (curses.KEY_LEFT, ord("h"), curses.KEY_RIGHT, ord("l"), 9):
                default = not default
            elif key in (ord("y"), ord("Y")):
                choice = 0
            elif key in (ord("n"), ord("N")):
                choice = 1
            elif key in (ord("\n"), ord("\r")):
                choice = 0 if default else 1
            elif key in (ord("q"), ord("Q"), 27):
                return None

        return choice == 0
    finally:
        curses.nocbreak()
        stdscr.keypad(False)
        curses.echo()
        curses.endwin()
