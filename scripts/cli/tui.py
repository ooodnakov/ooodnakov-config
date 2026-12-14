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


# Terminals send arrows either as SS3 (\x1bOA) or CSI (\x1b[A) sequences.
# ncurses' keypad decoding only knows the terminfo spellings, which leaves the
# CSI form to arrive as a bare ESC and cancel the dialog. Decode both here.
_ARROW_FINALS = {"A": "KEY_UP", "B": "KEY_DOWN", "C": "KEY_RIGHT", "D": "KEY_LEFT"}


def _arrow_key(final: int) -> int | None:
    if not _CURSES_AVAILABLE:
        return None
    name = _ARROW_FINALS.get(chr(final) if 0 <= final < 0x110000 else "")
    return getattr(curses, name) if name else None


def _read_key(win: curses.window) -> int:
    """Read one key, decoding CSI/SS3 arrow sequences into curses KEY_* codes."""
    key = win.getch()
    if key != 27:
        return key
    prefix = win.getch()
    if prefix not in (ord("["), ord("O")):
        return 27
    arrow = _arrow_key(win.getch())
    return 27 if arrow is None else arrow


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
    stdscr.keypad(True)

    try:
        selected: set[int] = set()
        cursor = 0
        offset = 0
        height = min(curses.LINES - 2, len(items) + 6)
        width = max(min(curses.COLS - 4, max(len(t) for t in items) + 10), len(instructions) + 2)

        win = curses.newwin(height, width, (curses.LINES - height) // 2, (curses.COLS - width) // 2)
        # Keypad mode is per window: without this the window decodes arrow keys
        # as a lone ESC and the picker treats it as a cancel.
        win.keypad(True)
        win.timeout(100)

        while True:
            win.clear()
            win.border()

            # Title
            win.addstr(0, 2, f" {title} ", curses.A_REVERSE | curses.A_BOLD)

            # Items (scrolling viewport keeps long lists fully reachable)
            visible = max(1, height - 4)
            if cursor < offset:
                offset = cursor
            elif cursor >= offset + visible:
                offset = cursor - visible + 1
            for slot, i in enumerate(range(offset, min(len(items), offset + visible))):
                y = slot + 2
                prefix = "[x]" if i in selected else "[ ]"
                marker = "▸" if cursor == i else " "
                attr = curses.A_REVERSE | curses.A_BOLD if cursor == i else curses.A_NORMAL
                text = f"{marker}{prefix} {items[i]}"
                with contextlib.suppress(curses.error):
                    win.addstr(y, 2, text[: max(0, width - 4)], attr)

            # Instructions
            instr_y = height - 2
            win.addstr(instr_y, 2, instructions[: width - 4], curses.A_DIM)

            win.refresh()

            try:
                key = _read_key(win)
            except curses.error:
                key = -1

            if key in (curses.KEY_UP, ord("k")):
                cursor = max(0, cursor - 1)
            elif key in (curses.KEY_DOWN, ord("j")):
                cursor = min(len(items) - 1, cursor + 1)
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
    stdscr.keypad(True)
    stdscr.timeout(-1)

    try:
        width = max(min(curses.COLS - 4, len(prompt) + 10), 40)
        height = 7
        win = curses.newwin(height, width, (curses.LINES - height) // 2, (curses.COLS - width) // 2)
        win.keypad(True)
        win.timeout(100)

        choice = -1
        while choice == -1:
            win.clear()
            win.border()
            win.addstr(0, 2, " Confirm ", curses.A_REVERSE | curses.A_BOLD)
            win.addstr(2, 4, prompt[: width - 8])
            yes_attr = curses.A_REVERSE | curses.A_BOLD if default else curses.A_NORMAL
            no_attr = curses.A_NORMAL if default else curses.A_REVERSE | curses.A_BOLD
            win.addstr(4, width // 2 - 10, "[ Yes ]", yes_attr)
            win.addstr(4, width // 2 + 2, "[  No  ]", no_attr)

            try:
                key = _read_key(win)
            except curses.error:
                key = -1

            if key in (curses.KEY_LEFT, ord("h"), curses.KEY_RIGHT, ord("l")):
                default = not default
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
