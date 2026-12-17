"""Unit tests for pure and mocked curses helpers in scripts/cli/tui.py."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from scripts.cli import tui


def test_is_interactive_respects_curses_env_and_ttys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tui, "_CURSES_AVAILABLE", False)
    assert tui.is_interactive() is False

    monkeypatch.setattr(tui, "_CURSES_AVAILABLE", True)
    monkeypatch.setenv("OOOCONF_INTERACTIVE", "0")
    assert tui.is_interactive() is False

    monkeypatch.setenv("OOOCONF_INTERACTIVE", "1")
    assert tui.is_interactive() is True

    monkeypatch.delenv("OOOCONF_INTERACTIVE", raising=False)
    monkeypatch.setattr(tui.sys, "stdout", SimpleNamespace(fileno=lambda: 1))
    monkeypatch.setattr(tui.sys, "stdin", SimpleNamespace(isatty=lambda: False))
    monkeypatch.setattr(tui.os, "isatty", lambda fd: True)
    assert tui.is_interactive() is True

    monkeypatch.setattr(tui.os, "isatty", lambda fd: False)
    monkeypatch.setattr(tui.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    assert tui.is_interactive() is True

    monkeypatch.setattr(tui.sys, "stdin", SimpleNamespace(isatty=lambda: False))
    assert tui.is_interactive() is False


def test_arrow_key_and_read_key_decoding(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tui, "_CURSES_AVAILABLE", False)
    assert tui._arrow_key(ord("A")) is None

    fake_curses = SimpleNamespace(KEY_UP=259, KEY_DOWN=258, KEY_RIGHT=261, KEY_LEFT=260)
    monkeypatch.setattr(tui, "_CURSES_AVAILABLE", True)
    monkeypatch.setattr(tui, "curses", fake_curses)

    assert tui._arrow_key(ord("A")) == 259
    assert tui._arrow_key(ord("D")) == 260
    assert tui._arrow_key(ord("Z")) is None
    assert tui._arrow_key(-1) is None

    # Regular key passes straight through.
    win = MagicMock()
    win.getch.side_effect = [ord("x")]
    assert tui._read_key(win) == ord("x")

    # Bare ESC (not '[' or 'O').
    win.getch.side_effect = [27, ord("x")]
    assert tui._read_key(win) == 27

    # CSI arrow up (\x1b[A) and SS3 arrow left (\x1bOD).
    win.getch.side_effect = [27, ord("["), ord("A")]
    assert tui._read_key(win) == 259
    win.getch.side_effect = [27, ord("O"), ord("D")]
    assert tui._read_key(win) == 260

    # Unknown escape sequence falls back to ESC.
    win.getch.side_effect = [27, ord("["), ord("Z")]
    assert tui._read_key(win) == 27

    # Extended CSI sequences: Home, End, BackTab, PgUp, PgDn, Delete.
    ext_curses = SimpleNamespace(
        KEY_UP=259,
        KEY_DOWN=258,
        KEY_RIGHT=261,
        KEY_LEFT=260,
        KEY_HOME=262,
        KEY_END=360,
        KEY_BTAB=353,
        KEY_PPAGE=339,
        KEY_NPAGE=338,
        KEY_DC=330,
    )
    monkeypatch.setattr(tui, "curses", ext_curses)
    for seq, expected in [
        ([27, ord("["), ord("H")], 262),
        ([27, ord("["), ord("F")], 360),
        ([27, ord("["), ord("Z")], 353),
        ([27, ord("["), ord("1"), ord("~")], 262),
        ([27, ord("["), ord("3"), ord("~")], 330),
        ([27, ord("["), ord("4"), ord("~")], 360),
        ([27, ord("["), ord("5"), ord("~")], 339),
        ([27, ord("["), ord("6"), ord("~")], 338),
        ([27, ord("["), ord("7"), ord("~")], 262),
        ([27, ord("["), ord("8"), ord("~")], 360),
        ([27, ord("["), ord("5"), ord("x")], 27),  # missing trailing ~
    ]:
        win.getch.side_effect = seq
        assert tui._read_key(win) == expected

    monkeypatch.setattr(tui, "_CURSES_AVAILABLE", False)
    assert tui._csi_key(ord("H")) is None


def test_interactive_select_and_confirm_non_tty_and_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    assert tui.interactive_select([]) is None

    monkeypatch.setattr(tui, "is_interactive", lambda: False)
    assert tui.interactive_select(["a", "b"]) is None

    monkeypatch.setattr(tui, "_CURSES_AVAILABLE", False)
    assert tui.confirm("Proceed?") is None

    class FakeCursesError(Exception):
        pass

    fake_curses = SimpleNamespace(error=FakeCursesError)
    monkeypatch.setattr(tui, "_CURSES_AVAILABLE", True)
    monkeypatch.setattr(tui, "curses", fake_curses)
    monkeypatch.setattr(tui, "is_interactive", lambda: True)
    monkeypatch.setattr(tui, "_curses_select", lambda *a: (_ for _ in ()).throw(FakeCursesError("no tty")))
    monkeypatch.setattr(tui, "_curses_confirm", lambda *a: (_ for _ in ()).throw(OSError("closed")))

    assert tui.interactive_select(["a"]) is None
    assert tui.confirm("Proceed?") is None


def _make_fake_curses(keys: list[int | Exception], *, lines: int = 24, cols: int = 80):
    win = MagicMock()
    key_iter = iter(keys)

    def _next_key():
        item = next(key_iter)
        if isinstance(item, Exception):
            raise item
        return item

    win.getch.side_effect = _next_key
    stdscr = MagicMock()
    fake_curses = SimpleNamespace(
        error=RuntimeError,
        LINES=lines,
        COLS=cols,
        KEY_UP=259,
        KEY_DOWN=258,
        KEY_LEFT=260,
        KEY_RIGHT=261,
        KEY_PPAGE=339,
        KEY_NPAGE=338,
        KEY_HOME=262,
        KEY_END=360,
        A_REVERSE=1,
        A_NORMAL=0,
        A_BOLD=4,
        A_DIM=2,
        initscr=MagicMock(return_value=stdscr),
        noecho=MagicMock(),
        cbreak=MagicMock(),
        start_color=MagicMock(),
        curs_set=MagicMock(),
        newwin=MagicMock(return_value=win),
        nocbreak=MagicMock(),
        echo=MagicMock(),
        endwin=MagicMock(),
    )
    return fake_curses, stdscr, win


def test_curses_select_navigation_toggle_all_none_and_cancel(monkeypatch: pytest.MonkeyPatch) -> None:
    # Select all -> clear -> move down -> toggle item 1 -> move up -> toggle item 0 -> confirm
    keys = [ord("a"), ord("n"), ord("j"), ord(" "), ord("k"), ord("l"), ord("\n")]
    fake_curses, stdscr, _win = _make_fake_curses(keys)
    monkeypatch.setattr(tui, "_CURSES_AVAILABLE", True)
    monkeypatch.setattr(tui, "curses", fake_curses)
    monkeypatch.setattr(tui, "is_interactive", lambda: True)

    result = tui.interactive_select(["alpha", "beta", "gamma"], title="Tools")
    assert result == ["alpha", "beta"]
    fake_curses.endwin.assert_called_once()
    stdscr.keypad.assert_any_call(False)

    # Quit returns None
    fake_curses_quit, _, _ = _make_fake_curses([ord("q")])
    monkeypatch.setattr(tui, "curses", fake_curses_quit)
    assert tui.interactive_select(["alpha"]) is None


def test_curses_select_scroll_paging_deselect_narrow_and_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    items = [f"item-{i:02d}" for i in range(12)]
    # Trigger: error retry, G (end -> scroll down), g (home -> scroll up),
    # PGDN, PGUP, toggle on then toggle off, toggle on then h deselect, G + space + Enter
    keys: list[int | Exception] = [
        RuntimeError("timeout"),
        ord("G"),
        ord("g"),
        338,  # KEY_NPAGE
        339,  # KEY_PPAGE
        ord(" "),
        ord(" "),
        ord(" "),
        ord("h"),
        ord("G"),
        ord(" "),
        ord("\n"),
    ]
    fake_curses, _, win = _make_fake_curses(keys, lines=8, cols=30)
    monkeypatch.setenv("OOOCONF_ASCII", "1")
    monkeypatch.setattr(tui, "_CURSES_AVAILABLE", True)
    monkeypatch.setattr(tui, "curses", fake_curses)
    monkeypatch.setattr(tui, "is_interactive", lambda: True)

    result = tui.interactive_select(items, title="Long List")
    assert result == ["item-11"]
    # Width must be clamped safely to terminal columns - 2 (<= 28)
    _h, w, _y, _x = fake_curses.newwin.call_args.args
    assert w <= 28
    # ASCII mode uses ^ and v scroll indicators
    written = [call.args[2] for call in win.addstr.call_args_list]
    assert any(text == "v" for text in written)
    assert any(text == "^" for text in written)


def test_curses_confirm_toggle_shortcuts_and_cancel(monkeypatch: pytest.MonkeyPatch) -> None:
    # Start default=False -> toggle with right arrow -> confirm True
    fake_curses, _, _ = _make_fake_curses([RuntimeError("retry"), 261, ord("\n")], cols=30)
    monkeypatch.setattr(tui, "_CURSES_AVAILABLE", True)
    monkeypatch.setattr(tui, "curses", fake_curses)
    assert tui.confirm("Continue?", default=False) is True

    # Direct y/n shortcuts
    fake_y, _, _ = _make_fake_curses([ord("y")])
    monkeypatch.setattr(tui, "curses", fake_y)
    assert tui.confirm("Proceed?", default=False) is True

    fake_n, _, _ = _make_fake_curses([ord("N")])
    monkeypatch.setattr(tui, "curses", fake_n)
    assert tui.confirm("Proceed?", default=True) is False

    # Tab toggles default
    fake_tab, _, _ = _make_fake_curses([9, ord("\n")])
    monkeypatch.setattr(tui, "curses", fake_tab)
    assert tui.confirm("Proceed?", default=True) is False

    # Cancel with bare ESC (followed by -1 timeout on sequence lookahead) -> None
    fake_curses_esc, _, _ = _make_fake_curses([27, -1])
    monkeypatch.setattr(tui, "curses", fake_curses_esc)
    assert tui.confirm("Continue?", default=True) is None


def test_curses_select_and_confirm_nerd_glyphs_on_utf8(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OOOCONF_ASCII", raising=False)
    monkeypatch.setattr(tui.sys, "stdout", SimpleNamespace(encoding="utf-8"))
    monkeypatch.setattr(tui, "_CURSES_AVAILABLE", True)
    monkeypatch.setattr(tui, "is_interactive", lambda: True)

    fake_sel, _, sel_win = _make_fake_curses([ord(" "), ord("\n")])
    monkeypatch.setattr(tui, "curses", fake_sel)
    assert tui.interactive_select(["alpha", "beta"], title="Tools") == ["alpha"]
    sel_written = "\n".join(call.args[2] for call in sel_win.addstr.call_args_list)
    assert "\uf0ca" in sel_written  # list title icon
    assert "\uf105" in sel_written  # pointer icon
    assert "\uf096" in sel_written  # unchecked box
    assert "\uf14a" in sel_written  # checked box

    fake_cfm, _, cfm_win = _make_fake_curses([ord("y")])
    monkeypatch.setattr(tui, "curses", fake_cfm)
    assert tui.confirm("Proceed?", default=False) is True
    cfm_written = "\n".join(call.args[2] for call in cfm_win.addstr.call_args_list)
    assert "\uf059" in cfm_written
    assert "\uf00c" in cfm_written
    assert "\uf057" in cfm_written
