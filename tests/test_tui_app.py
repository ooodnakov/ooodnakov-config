"""Tests for the oooconf TUI dashboard's pure logic in scripts/cli/tui_app.py."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts/cli"))

import tui_app  # noqa: E402
from oooconf_cli_spec import load_cli_spec  # noqa: E402

SPEC_PATH = ROOT / "scripts/cli/oooconf-cli-spec.toml"


def _spec():
    return load_cli_spec(SPEC_PATH)


def _entry(name: str, group: str = "G", platforms: tuple[str, ...] = ("linux", "windows")) -> tui_app.Entry:
    return tui_app.Entry(
        name=name,
        description=f"{name} description",
        handler_id=f"oooconf.{name}",
        platforms=platforms,
        group=group,
    )


def _state(names: list[str], platforms: tuple[str, ...] = ("linux",)) -> tui_app.AppState:
    return tui_app.AppState(entries=[_entry(n) for n in names], platforms=platforms)


def test_build_entries_groups_tui_and_skips_aliases() -> None:
    entries = tui_app.build_entries(_spec())
    by_name = {e.name: e for e in entries}
    assert entries[0].name == "bootstrap"
    assert by_name["tui"].group == "Inspect & Validate"
    assert by_name["tui"].handler_id == "oooconf.tui"
    for alias in ("check", "preview", "upgrade", "help"):
        assert alias not in by_name


def test_fuzzy_filter_ranks_prefix_first() -> None:
    entries = [_entry("install"), _entry("doctor"), _entry("dry-run"), _entry("delete")]
    assert tui_app.filter_entries(entries, "doc")[0].name == "doctor"
    assert tui_app.filter_entries(entries, "dctr")[0].name == "doctor"
    assert tui_app.filter_entries(entries, "zzzz") == []
    assert tui_app.filter_entries(entries, "") == entries


def test_layout_wide_and_stacked() -> None:
    _h, sidebar, preview, _f = tui_app.compute_layout(120, 40)
    assert (sidebar.x, sidebar.w) == (0, 40)
    assert (preview.x, preview.w) == (40, 80)
    _h, sidebar, preview, _f = tui_app.compute_layout(80, 24)
    assert sidebar.w == 26
    assert preview.x == 26
    _h, sidebar, preview, _f = tui_app.compute_layout(50, 24)
    assert sidebar.w == 50
    assert preview.y == sidebar.y + sidebar.h


def test_truncate_and_wrap_respect_display_width() -> None:
    assert tui_app.display_width("あ") == 2
    assert tui_app.truncate("abcdef", 4) == "abc…"
    assert tui_app.wrap_hard("aabbcc", 2) == ["aa", "bb", "cc"]
    assert tui_app.wrap_hard("ab\ncd", 10) == ["ab", "cd"]
    assert tui_app.word_wrap("runs the full install flow now", 12) == [
        "runs the",
        "full install",
        "flow now",
    ]
    assert tui_app.word_wrap("  indented line here", 10) == ["  indented", "  line", "  here"]
    assert all(len(line) <= 8 for line in tui_app.word_wrap("supercalifragilistic expialidocious", 8))


def test_navigation_and_quit() -> None:
    state = _state(["doctor", "status", "plan"])
    assert state.handle_key("DOWN") == "none"
    assert state.current is not None
    assert state.current.name == "status"
    state.handle_key("j")
    state.handle_key("j")  # clamps at the end
    assert state.current is not None
    assert state.current.name == "plan"
    state.handle_key("g")
    assert state.current is not None
    assert state.current.name == "doctor"
    state.handle_key("G")
    assert state.current is not None
    assert state.current.name == "plan"
    state.handle_key("g")
    assert state.handle_key("q") == "quit"


def test_filter_typing_and_clear() -> None:
    state = _state(["doctor", "status", "install"])
    state.handle_key("/")
    assert state.filtering is True
    for ch in "doc":
        state.handle_key(ch)
    assert state.query == "doc"
    assert state.filtered
    assert state.filtered[0].name == "doctor"
    state.handle_key("ENTER")
    assert state.filtering is False
    assert state.query == "doc"
    state.handle_key("/")
    state.handle_key("ESC")
    assert state.query == ""
    assert state.filtering is False


def test_run_decisions_captured_confirm_external() -> None:
    safe = _state(["doctor"])
    assert safe.handle_key("ENTER") == "run_captured"

    destructive = _state(["install"])
    assert destructive.handle_key("ENTER") == "confirm"
    assert destructive.pending is not None
    assert destructive.pending.name == "install"
    assert destructive.handle_key("y") == "run_external"
    assert destructive.pending is None

    cancel = _state(["delete"])
    assert cancel.handle_key("e") == "confirm"
    assert cancel.handle_key("n") == "none"
    assert "cancelled" in cancel.status

    external_safe = _state(["doctor"])
    assert external_safe.handle_key("e") == "run_external"


def test_run_decisions_platform_and_self_guards() -> None:
    windows_only = tui_app.AppState(entries=[_entry("bootstrap", platforms=("linux", "macos"))], platforms=("windows",))
    assert windows_only.handle_key("ENTER") == "none"
    assert "not available" in windows_only.status

    self_state = _state(["tui"])
    assert self_state.handle_key("ENTER") == "none"
    assert "already" in self_state.status


def test_tab_cycles_focus_and_output_back() -> None:
    state = _state(["doctor", "status"])
    state.handle_key("TAB")
    assert state.focus == "preview"
    state.handle_key("TAB")
    assert state.focus == "list"
    state.output = ["line"]
    state.focus = "preview"
    state.handle_key("TAB")
    assert state.focus == "output"
    assert state.handle_key("q") == "none"
    assert state.focus == "list"
    assert state.output == []


def test_build_command_argv_per_platform() -> None:
    root = Path("/repo")
    win = tui_app.build_command_argv("doctor", root, "windows")
    assert win[0] == "pwsh"
    assert win[-1] == "doctor"
    assert "ooodnakov.ps1" in win[-2]
    unix = tui_app.build_command_argv("doctor", root, "unix")
    assert unix[0] == "bash"
    assert unix[-1] == "doctor"
    assert "ooodnakov.sh" in unix[-2]


def test_preview_lines_include_usage(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OOOCONF_COLOR", "never")
    monkeypatch.setenv("OOOCONF_ASCII", "1")
    spec = _spec()
    entry = next(e for e in tui_app.build_entries(spec) if e.name == "doctor")
    lines = tui_app.preview_lines(entry, spec, ROOT, "unix")
    texts = [text for text, _role in lines]
    assert "doctor" in texts[0]
    assert any(t.startswith("Usage:") for t in texts)
    assert any("oooconf.doctor" in t for t in texts)


def test_palette_roles_follow_active_theme(monkeypatch: pytest.MonkeyPatch) -> None:
    for palette in tui_app.cli_ui.THEME_COLORS.values():
        roles = tui_app._palette_roles(palette)
        assert roles["section"] == palette["section"]
        assert roles["ok"] == palette["ok"]
        assert roles["fail"] == palette["fail"]
        assert roles["info"] == palette["info"]
    monkeypatch.setenv("OOOCONF_THEME", "gruvbox")
    gruvbox = tui_app.cli_ui.THEME_COLORS["gruvbox"]
    assert tui_app._palette_roles()["ok"] == gruvbox["ok"]
    assert tui_app._palette_roles()["fail"] == gruvbox["fail"]
    monkeypatch.setenv("OOOCONF_THEME", "no-such-theme")
    assert tui_app._palette_roles() == tui_app._palette_roles(tui_app.cli_ui.THEME_COLORS["default"])


def test_every_render_role_maps_to_the_theme() -> None:
    entry = _entry("doctor")
    spec = _spec()
    roles = {role for _text, role in tui_app.preview_lines(entry, spec, ROOT, "unix")}
    roles |= {role for _text, role in tui_app.HELP_LINES}
    roles |= {"selected", "header", "section", "ok", "warn", "fail", "info", "muted", "plain", "blank"}
    for role in roles - {"plain", "blank", "selected"}:
        assert role in tui_app._ROLE_COLORS, role


class _FakeWin:
    def __init__(self, rows: int = 24, cols: int = 80) -> None:
        self._size = (rows, cols)
        self.writes: list[tuple[int, int, str]] = []

    def getmaxyx(self):
        return self._size

    def erase(self):
        pass

    def refresh(self):
        pass

    def addstr(self, y, x, text, attr=0):
        self.writes.append((y, x, text))


def test_draw_smoke_renders_sidebar_preview_footer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OOOCONF_COLOR", "never")
    monkeypatch.setenv("OOOCONF_ASCII", "1")
    win = _FakeWin()
    state = _state(["doctor", "status"])
    state.cursor = 0
    tui_app.draw(win, state, _spec(), ROOT, "unix")
    rendered = "\n".join(text for _y, _x, text in win.writes)
    assert "COMMANDS" in rendered
    assert "doctor" in rendered
    assert "Usage:" in rendered
    assert "filter" in rendered


def test_main_list_and_guards(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    assert tui_app.main(["--repo-root", str(ROOT), "--list"]) == 0
    out = capsys.readouterr().out
    assert "tui\topen the interactive terminal dashboard" in out

    monkeypatch.setenv("OOOCONF_TUI_INNER", "1")
    assert tui_app.main(["--repo-root", str(ROOT)]) == 2
    assert "already inside" in capsys.readouterr().err
    monkeypatch.delenv("OOOCONF_TUI_INNER")

    monkeypatch.setattr(tui_app, "_CURSES_AVAILABLE", False)
    assert tui_app.main(["--repo-root", str(ROOT)]) == 2
    assert "interactive terminal" in capsys.readouterr().err
