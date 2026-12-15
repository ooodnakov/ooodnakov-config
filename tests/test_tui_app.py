"""Tests for the oooconf TUI dashboard's pure logic in scripts/cli/tui_app.py."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts/cli"))

import tui_app  # noqa: E402
from oooconf_cli_spec import load_cli_spec  # noqa: E402
from tui_app import Rect  # noqa: E402

SPEC_PATH = ROOT / "scripts/cli/oooconf-cli-spec.toml"


def _spec():
    return load_cli_spec(SPEC_PATH)


def _entry(
    name: str,
    group: str = "G",
    platforms: tuple[str, ...] = ("linux", "windows"),
    children: tuple[tui_app.Entry, ...] = (),
) -> tui_app.Entry:
    return tui_app.Entry(
        path=(name,),
        description=f"{name} description",
        handler_id=f"oooconf.{name}",
        platforms=platforms,
        group=group,
        children=children,
    )


def _state(names: list[str], platforms: tuple[str, ...] = ("linux",)) -> tui_app.AppState:
    return tui_app.AppState(entries=[_entry(n) for n in names], platforms=platforms)


def test_build_entries_tree_groups_tui_and_skips_aliases() -> None:
    spec = _spec()
    entries = tui_app.build_entries(spec)
    by_name = {e.name: e for e in entries}
    assert entries[0].name == "bootstrap"
    assert by_name["tui"].group == "Inspect & Validate"
    assert by_name["tui"].handler_id == "oooconf.tui"
    for alias in ("check", "preview", "upgrade", "help"):
        assert alias not in by_name

    agents = by_name["agents"]
    assert agents.has_children
    assert any(child.path == ("agents", "sync") for child in agents.children)
    mcp = next(child for child in agents.children if child.name == "mcp")
    assert mcp.path == ("agents", "mcp")
    assert [child.name for child in mcp.children] == ["sync", "status", "add"]
    assert mcp.children[1].full_name == "agents mcp status"
    assert [child.name for child in by_name["secrets"].children] == [
        "login",
        "unlock",
        "sync",
        "doctor",
        "list",
        "ls",
        "status",
        "logout",
        "add",
        "remove",
        "rm",
        "del",
    ]

    assert tui_app.find_command_node(spec, ("agents", "mcp", "status")).handler_id == "oooconf.agents.mcp.status"
    assert tui_app.find_command_node(spec, ("agents", "nope")) is None
    assert tui_app.find_command_node(spec, ()) is None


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
    assert tui_app.word_wrap("runs the full install flow now", 12) == ["runs the", "full install", "flow now"]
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


def test_tree_navigation_enter_open_back() -> None:
    state = tui_app.AppState(entries=tui_app.build_entries(_spec()), platforms=("windows",))
    names = [e.name for e in state.visible_entries]
    state.cursor = names.index("agents")
    assert state.handle_key("ENTER") == "none"
    assert state.scope == ("agents",)
    assert [e.name for e in state.visible_entries][:2] == ["detect", "sync"]

    names = [e.name for e in state.visible_entries]
    state.cursor = names.index("mcp")
    assert state.handle_key("RIGHT") == "none"
    assert state.scope == ("agents", "mcp")
    assert [e.name for e in state.visible_entries] == ["sync", "status", "add"]

    names = [e.name for e in state.visible_entries]
    state.cursor = names.index("status")
    assert state.handle_key("ENTER") == "run_captured"

    assert state.handle_key("LEFT") == "none"
    assert state.scope == ("agents",)
    assert state.current is not None
    assert state.current.name == "mcp"
    assert state.handle_key("ESC") == "none"
    assert state.scope == ()
    assert state.current is not None
    assert state.current.name == "agents"

    # Returning to a parent restores the cursor on the child we came from.
    state.handle_key("ENTER")
    assert state.scope == ("agents",)
    assert state.handle_key("h") == "none"
    assert state.scope == ()
    assert state.current is not None
    assert state.current.name == "agents"


def test_run_decisions_captured_confirm_external() -> None:
    safe = _state(["doctor"])
    assert safe.handle_key("ENTER") == "run_captured"

    external_safe = _state(["doctor"])
    assert external_safe.handle_key("e") == "run_external"

    destructive = _state(["install"])
    assert destructive.handle_key("ENTER") == "confirm"
    assert destructive.pending is not None
    assert destructive.pending.full_name == "install"
    assert destructive.handle_key("y") == "run_external"
    assert destructive.pending is None

    cancel = _state(["delete"])
    assert cancel.handle_key("e") == "confirm"
    assert cancel.handle_key("n") == "none"
    assert "cancelled: delete" in cancel.status
    assert cancel.pending is None

    container = tui_app.AppState(entries=tui_app.build_entries(_spec()), platforms=("windows",))
    names = [e.name for e in container.visible_entries]
    container.cursor = names.index("agents")
    assert container.handle_key("e") == "confirm"
    assert container.pending is not None
    assert container.pending.full_name == "agents"
    assert container.handle_key("ENTER") == "run_external"


def test_run_decisions_platform_and_self_guards() -> None:
    windows_only = tui_app.AppState(entries=[_entry("bootstrap", platforms=("linux", "macos"))], platforms=("windows",))
    assert windows_only.handle_key("ENTER") == "none"
    assert "bootstrap is not available" in windows_only.status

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


def test_build_command_argv_per_platform_and_depth() -> None:
    root = Path("/repo")
    win = tui_app.build_command_argv(("agents", "mcp", "status"), root, "windows")
    assert win[0] == "pwsh"
    assert win[-3:] == ["agents", "mcp", "status"]
    assert any("ooodnakov.ps1" in arg for arg in win)
    unix = tui_app.build_command_argv(["wm", "bar", "status"], root, "unix")
    assert unix[0] == "bash"
    assert unix[-3:] == ["wm", "bar", "status"]
    assert any("ooodnakov.sh" in arg for arg in unix)
    single = tui_app.build_command_argv("doctor", root, "unix")
    assert single[-1] == "doctor"


def test_preview_lines_include_usage_and_tree_hints(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OOOCONF_COLOR", "never")
    monkeypatch.setenv("OOOCONF_ASCII", "1")
    spec = _spec()
    entries = tui_app.build_entries(spec)
    by_name = {e.name: e for e in entries}

    doctor = by_name["doctor"]
    lines = tui_app.preview_lines(doctor, spec, ROOT, "unix")
    texts = [text for text, _role in lines]
    assert "doctor" in texts[0]
    assert any(t.startswith("Usage:") for t in texts)
    assert any("oooconf.doctor" in t for t in texts)
    assert any("runs here" in t for t in texts)

    agents = by_name["agents"]
    agents_texts = [text for text, _role in tui_app.preview_lines(agents, spec, ROOT, "windows")]
    assert "oooconf agents" in agents_texts[0]
    assert any("11 subcommands" in t for t in agents_texts)
    assert any("opens subcommands" in t for t in agents_texts)

    mcp = next(child for child in agents.children if child.name == "mcp")
    nested = next(child for child in mcp.children if child.name == "status")
    nested_texts = [text for text, _role in tui_app.preview_lines(nested, spec, ROOT, "windows")]
    assert "oooconf agents mcp status" in nested_texts[0]
    assert any(t.startswith("Usage: oooconf agents mcp status") for t in nested_texts)
    assert any("runs here" in t for t in nested_texts)

    install = by_name["install"]
    install_texts = [text for text, _role in tui_app.preview_lines(install, spec, ROOT, "windows")]
    assert any("asks to confirm" in t for t in install_texts)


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
    spec = _spec()
    roles: set[str] = set()
    for entry in tui_app._iter_entries(tui_app.build_entries(spec)):
        roles |= {role for _text, role in tui_app.preview_lines(entry, spec, ROOT, "unix")}
    roles |= {role for _text, role in tui_app.HELP_LINES}
    roles |= {"selected", "header", "section", "ok", "warn", "fail", "info", "muted", "plain", "blank"}
    for role in roles - {"plain", "blank", "selected"}:
        assert role in tui_app._ROLE_COLORS, role


def _is_pua(ch: str) -> bool:
    code = ord(ch)
    return 0xE000 <= code <= 0xF8FF or 0xF0000 <= code <= 0xFFFFD


def test_tui_glyph_tables_have_same_keys_and_ascii_fallback() -> None:
    nerd = tui_app._TUI_GLYPHS_NERD
    ascii_glyphs = tui_app._TUI_GLYPHS_ASCII
    expected = {
        "pointer",
        "chevron_down",
        "arrow_left",
        "arrow_right",
        "arrow_up",
        "arrow_down",
        "folder",
        "file",
        "check",
        "warn",
        "fail",
        "info",
        "dot",
        "keyboard",
        "help",
        "search",
        "terminal",
        "clock",
        "theme",
        "enter",
        "pane",
        "power",
        "linux",
        "apple",
        "windows",
    }
    assert set(nerd) == set(ascii_glyphs) == expected
    for value in nerd.values():
        assert value
        assert all(_is_pua(ch) for ch in value)
    for value in ascii_glyphs.values():
        assert value
        assert not any(_is_pua(ch) for ch in value)
    assert ascii_glyphs["pointer"] == ">"
    assert ascii_glyphs["arrow_left"] == "<-"
    assert ascii_glyphs["folder"] == "[+]"
    assert ascii_glyphs["file"] == "[.]"
    assert ascii_glyphs["enter"] == "Enter"
    assert ascii_glyphs["check"] == "[ok]"


def test_glyph_and_frame_selection_nerd_vs_ascii(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tui_app, "_nerd_enabled", lambda: True)
    assert tui_app._glyph("pointer") == "\uf105"
    assert tui_app._glyph("enter") == "\uf149"
    nerd_frame = tui_app._frame_chars()
    assert nerd_frame["tl"] == "╭"
    assert nerd_frame["v"] == "│"

    monkeypatch.setattr(tui_app, "_nerd_enabled", lambda: False)
    assert tui_app._glyph("pointer") == ">"
    assert tui_app._glyph("enter") == "Enter"
    ascii_frame = tui_app._frame_chars()
    assert ascii_frame["tl"] == "+"
    assert ascii_frame["v"] == "|"


def test_icon_prefix_only_in_nerd_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tui_app, "_nerd_enabled", lambda: False)
    assert tui_app._icon_prefix("terminal") == ""
    assert tui_app._icon_prefix("folder") == ""

    monkeypatch.setattr(tui_app, "_nerd_enabled", lambda: True)
    assert tui_app._icon_prefix("terminal") == tui_app._TUI_GLYPHS_NERD["terminal"] + " "
    assert tui_app._icon_prefix("enter") == "\uf149 "


def test_footer_hint_uses_glyphs_and_context(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tui_app, "_nerd_enabled", lambda: False)
    monkeypatch.setenv("OOOCONF_COLOR", "never")

    doctor = _state(["doctor"])
    hint, _role = tui_app._footer_hint(doctor)
    assert "navigate" in hint
    assert "^v navigate" in hint
    assert "/ filter" in hint
    assert "run here" in hint
    assert "Enter run here" in hint
    assert "terminal" in hint
    assert "term terminal" not in hint
    assert "? help" in hint
    assert "quit" in hint
    assert "q quit" in hint

    container = tui_app.AppState(entries=tui_app.build_entries(_spec()), platforms=("windows",))
    names = [e.name for e in container.visible_entries]
    container.cursor = names.index("agents")
    hint, _role = tui_app._footer_hint(container)
    assert "open subcommands" in hint
    assert "Enter open subcommands" in hint

    assert container.handle_key("ENTER") == "none"
    assert container.scope == ("agents",)
    hint, _role = tui_app._footer_hint(container)
    assert "back" in hint
    assert "<- back" in hint

    filtering = _state(["doctor", "status"])
    filtering.filtering = True
    filtering.query = "doc"
    hint, _role = tui_app._footer_hint(filtering)
    assert "filter: /doc" in hint
    assert "done" in hint

    output = _state(["doctor"])
    output.output = ["line"]
    hint, _role = tui_app._footer_hint(output)
    assert "back to list" in hint

    status = _state(["doctor"])
    status.status = "boom"
    hint, _role = tui_app._footer_hint(status)
    assert "boom" in hint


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
    monkeypatch.setenv("OOOCONF_THEME", "gruvbox")
    win = _FakeWin()
    state = _state(["doctor", "status"], platforms=("windows",))
    state.cursor = 0
    tui_app.draw(win, state, _spec(), ROOT, "windows")
    rendered = "\n".join(text for _y, _x, text in win.writes)
    assert "COMMANDS" in rendered
    assert "doctor" in rendered
    assert "Usage:" in rendered
    assert "filter" in rendered
    assert "Preview" in rendered
    assert "+" in rendered
    assert "oooconf — control center" in rendered
    assert "gruvbox · windows" in rendered
    assert "Enter runs here and shows output" in rendered
    assert "term oooconf" not in rendered
    assert "theme gruvbox" not in rendered
    assert "pane pane" not in rendered
    assert "clk " not in rendered
    assert all(not (0xE000 <= ord(ch) <= 0xF8FF or 0xF0000 <= ord(ch) <= 0xFFFFD) for ch in rendered)


def test_draw_smoke_in_subcommands_shows_breadcrumb(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OOOCONF_COLOR", "never")
    monkeypatch.setenv("OOOCONF_ASCII", "1")
    state = tui_app.AppState(entries=tui_app.build_entries(_spec()), platforms=("windows",))
    names = [e.name for e in state.visible_entries]
    state.cursor = names.index("agents")
    state.handle_key("ENTER")
    names = [e.name for e in state.visible_entries]
    state.cursor = names.index("mcp")
    win = _FakeWin(rows=30, cols=100)
    tui_app.draw(win, state, _spec(), ROOT, "windows")
    rendered = "\n".join(text for _y, _x, text in win.writes)
    assert "oooconf > agents" in rendered
    assert "detect" in rendered
    assert "mcp" in rendered
    assert "open subcommands" in rendered
    assert "Enter opens subcommands" in rendered
    assert "<- back" in rendered
    assert "3 subcommands" in rendered
    assert "[+] 3 subcommands" not in rendered
    assert "term " not in rendered


def test_draw_nerd_mode_uses_icons_and_rounded_frames(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tui_app, "_nerd_enabled", lambda: True)
    monkeypatch.setenv("OOOCONF_COLOR", "never")
    spec = _spec()
    state = tui_app.AppState(entries=tui_app.build_entries(spec), platforms=("windows",))
    names = [e.name for e in state.visible_entries]
    state.cursor = names.index("agents")
    assert state.handle_key("ENTER") == "none"
    assert state.scope == ("agents",)

    names = [e.name for e in state.visible_entries]
    state.cursor = names.index("mcp")

    win = _FakeWin(rows=30, cols=100)
    tui_app.draw(win, state, spec, ROOT, "windows")
    rendered = "\n".join(text for _y, _x, text in win.writes)
    assert "╭" in rendered
    assert "╮" in rendered
    assert "│" in rendered
    assert "\uf105" in rendered
    assert "\uf07b" in rendered or "\uf15b" in rendered
    assert "Preview" in rendered
    assert "\uf149" in rendered
    assert tui_app._TUI_GLYPHS_NERD["terminal"] in rendered
    assert tui_app._TUI_GLYPHS_NERD["theme"] in rendered
    assert tui_app._TUI_GLYPHS_NERD["clock"] in rendered
    preview_hint = next((text for _y, _x, text in win.writes if "opens subcommands" in text), "")
    assert tui_app._TUI_GLYPHS_NERD["enter"] in preview_hint
    assert tui_app._TUI_GLYPHS_NERD["terminal"] in preview_hint
    lines = [text for _y, _x, text in win.writes]
    assert any("╭" in line and "Preview" in line for line in lines)
    assert any("╭" in line and ("COMMANDS" in line or "oooconf" in line) for line in lines)

    state.show_help = True
    help_win = _FakeWin(rows=30, cols=100)
    tui_app.draw(help_win, state, spec, ROOT, "windows")
    help_rendered = "\n".join(text for _y, _x, text in help_win.writes)
    assert "\uf11c" in help_rendered

    state.show_help = False
    pending = tui_app.AppState(entries=tui_app.build_entries(spec), platforms=("windows",))
    pending_names = [e.name for e in pending.visible_entries]
    pending.cursor = pending_names.index("install")
    assert pending.handle_key("ENTER") == "confirm"
    assert pending.pending is not None
    pending_win = _FakeWin(rows=30, cols=100)
    tui_app.draw(pending_win, pending, spec, ROOT, "windows")
    pending_rendered = "\n".join(text for _y, _x, text in pending_win.writes)
    assert "\uf071" in pending_rendered


def test_panel_inner_rect_has_padding(monkeypatch: pytest.MonkeyPatch) -> None:
    win = _FakeWin(rows=10, cols=40)
    inner = tui_app._draw_panel(win, Rect(0, 0, 20, 5), "Title", "1/2")
    assert inner == Rect(2, 1, 16, 3)
    rendered = "\n".join(text for _y, _x, text in win.writes)
    assert "+" in rendered

    monkeypatch.setattr(tui_app, "_nerd_enabled", lambda: True)
    nerd_win = _FakeWin(rows=10, cols=40)
    assert tui_app._draw_panel(nerd_win, Rect(0, 0, 20, 5), "Title", "1/2") == Rect(2, 1, 16, 3)
    nerd_rendered = "\n".join(text for _y, _x, text in nerd_win.writes)
    assert "╭" in nerd_rendered

    small_win = _FakeWin(rows=10, cols=40)
    small = Rect(0, 0, 7, 5)
    assert tui_app._draw_panel(small_win, small, "Title", "1/2") == small
    assert small_win.writes == []


def test_main_list_and_guards(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    assert tui_app.main(["--repo-root", str(ROOT), "--list"]) == 0
    out = capsys.readouterr().out
    assert "tui\topen the interactive terminal dashboard" in out
    assert "agents mcp status\tshow managed MCP status" in out

    monkeypatch.setenv("OOOCONF_TUI_INNER", "1")
    assert tui_app.main(["--repo-root", str(ROOT)]) == 2
    assert "already inside" in capsys.readouterr().err
    monkeypatch.delenv("OOOCONF_TUI_INNER")

    monkeypatch.setattr(tui_app, "_CURSES_AVAILABLE", False)
    assert tui_app.main(["--repo-root", str(ROOT)]) == 2
    assert "interactive terminal" in capsys.readouterr().err
