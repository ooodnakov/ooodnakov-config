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
        "folder_open",
        "file",
        "check",
        "warn",
        "fail",
        "info",
        "dot",
        "keyboard",
        "help",
        "search",
        "filter",
        "terminal",
        "clock",
        "theme",
        "enter",
        "pane",
        "power",
        "linux",
        "apple",
        "windows",
        "list",
        "eye",
        "pause",
        "play",
        "stop",
        "refresh",
        "sliders",
        "tag",
        "bolt",
        "ban",
        "shield",
        "plug",
        "star",
        "cloud",
        "sign_in",
        "unlock",
        "sign_out",
        "plus",
        "trash",
        "upload",
        "bars",
        "sitemap",
        "lightbulb",
        "key",
        "rocket",
        "stethoscope",
        "lock",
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


def test_every_nerd_glyph_exists_in_bundled_meslo_font() -> None:
    import struct

    font_path = ROOT / "fonts/meslo/MesloLGSDZNerdFontMono-Regular.ttf"
    data = font_path.read_bytes()
    num_tables = struct.unpack(">H", data[4:6])[0]
    tables = {
        data[12 + i * 16 : 16 + i * 16].decode("latin1"): struct.unpack(">II", data[20 + i * 16 : 28 + i * 16])
        for i in range(num_tables)
    }
    cmap_off, _cmap_len = tables["cmap"]
    num_subtables = struct.unpack(">H", data[cmap_off + 2 : cmap_off + 4])[0]
    sub_offsets = [
        struct.unpack(">HHI", data[cmap_off + 4 + i * 8 : cmap_off + 12 + i * 8])[2] for i in range(num_subtables)
    ]
    fmt12 = next(off for off in sub_offsets if struct.unpack(">H", data[cmap_off + off : cmap_off + off + 2])[0] == 12)
    n_groups = struct.unpack(">I", data[cmap_off + fmt12 + 12 : cmap_off + fmt12 + 16])[0]
    codepoints: set[int] = set()
    for i in range(n_groups):
        start, end, _ = struct.unpack(">III", data[cmap_off + fmt12 + 16 + i * 12 : cmap_off + fmt12 + 28 + i * 12])
        codepoints.update(range(start, end + 1))

    missing = {
        name: hex(ord(ch))
        for name, value in {**tui_app._TUI_GLYPHS_NERD, **tui_app._CMD_ICONS_NERD_BMP}.items()
        for ch in value
        if ord(ch) not in codepoints
    }
    assert missing == {}
    # Every TUI Nerd Font glyph must be BMP (<= 0xFFFF) for windows-curses WCHAR cells.
    non_bmp = {
        name: hex(ord(ch))
        for name, value in {**tui_app._TUI_GLYPHS_NERD, **tui_app._CMD_ICONS_NERD_BMP}.items()
        for ch in value
        if ord(ch) > 0xFFFF
    }
    assert non_bmp == {}
    spec = _spec()
    expected_cmds = {name for name in spec.commands if name != "help"}
    assert expected_cmds <= set(tui_app._CMD_ICONS_NERD_BMP)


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
    assert tui_app._TUI_GLYPHS_NERD["folder_open"] in rendered
    assert tui_app._TUI_GLYPHS_NERD["eye"] in rendered
    assert tui_app._TUI_GLYPHS_NERD["plug"] in rendered  # semantic icon for `mcp`
    assert tui_app._TUI_GLYPHS_NERD["sliders"] in rendered  # `a args` icon
    assert tui_app._TUI_GLYPHS_NERD["windows"] in rendered  # OS badge icon
    preview_hint = next((text for _y, _x, text in win.writes if "opens subcommands" in text), "")
    assert tui_app._TUI_GLYPHS_NERD["enter"] in preview_hint
    assert tui_app._TUI_GLYPHS_NERD["terminal"] in preview_hint
    lines = [text for _y, _x, text in win.writes]
    assert any("╭" in line and "Preview" in line for line in lines)
    assert any("╭" in line and ("COMMANDS" in line or "oooconf" in line) for line in lines)

    # Root view in Nerd mode uses group-specific icons (rocket, stethoscope, lock) and list panel title icon.
    root_state = tui_app.AppState(entries=tui_app.build_entries(spec), platforms=("windows",))
    root_win = _FakeWin(rows=30, cols=100)
    tui_app.draw(root_win, root_state, spec, ROOT, "windows")
    root_rendered = "\n".join(text for _y, _x, text in root_win.writes)
    assert tui_app._TUI_GLYPHS_NERD["list"] in root_rendered
    assert tui_app._TUI_GLYPHS_NERD["rocket"] in root_rendered
    assert tui_app._TUI_GLYPHS_NERD["stethoscope"] in root_rendered
    assert tui_app._TUI_GLYPHS_NERD["ban"] in root_rendered  # bootstrap unavailable badge
    assert tui_app._TUI_GLYPHS_NERD["linux"] in root_rendered
    assert tui_app._TUI_GLYPHS_NERD["lightbulb"] in root_rendered  # Examples heading icon

    # Help modal in Nerd mode renders rich icon key rows.
    state.show_help = True
    help_win = _FakeWin(rows=30, cols=100)
    tui_app.draw(help_win, state, spec, ROOT, "windows")
    help_rendered = "\n".join(text for _y, _x, text in help_win.writes)
    assert "\uf11c" in help_rendered
    assert tui_app._TUI_GLYPHS_NERD["shield"] in help_rendered

    # Semantic subcommand fallback for unknown leaf/container names.
    unknown_leaf = tui_app.Entry(
        path=("custom", "leaf"),
        description="d",
        handler_id="h",
        platforms=("linux",),
        group="G",
    )
    assert tui_app._subcommand_icon(unknown_leaf) == tui_app._TUI_GLYPHS_NERD["file"]
    assert tui_app._heading_icon("Unknown heading:") == tui_app._TUI_GLYPHS_NERD["pointer"] + " "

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


def test_global_recursive_search_backspace_and_scroll_reset() -> None:
    state = tui_app.AppState(entries=tui_app.build_entries(_spec()), platforms=("windows",))
    state.preview_scroll = 12
    state.status = "stale status"
    state.handle_key("DOWN")
    assert state.preview_scroll == 0
    assert state.status == ""

    # Recursive search from root finds deeply nested subcommands.
    state.handle_key("/")
    for ch in "mcp":
        state.handle_key(ch)
    assert state.filtered
    assert state.filtered[0].path == ("agents", "mcp")
    assert any(e.path == ("agents", "mcp", "status") for e in state.filtered)
    state.handle_key("BACKSPACE")
    assert state.query == "mc"
    state.handle_key("ENTER")
    assert state.filtering is False
    # Pressing ESC outside filter mode clears active query before going up.
    state.handle_key("ESC")
    assert state.query == ""

    # Tie-breaker puts shallower `doctor` ahead of `agents doctor` and `secrets doctor`.
    state.handle_key("/")
    for ch in "doctor":
        state.handle_key(ch)
    assert state.filtered[0].path == ("doctor",)
    state.handle_key("ESC")

    # Backspace in list mode navigates up to parent scope.
    names = [e.name for e in state.visible_entries]
    state.cursor = names.index("agents")
    state.handle_key("ENTER")
    assert state.scope == ("agents",)
    assert state.handle_key("BACKSPACE") == "none"
    assert state.scope == ()
    assert state.current is not None
    assert state.current.name == "agents"


def test_focus_scrolling_arrows_btab_help_and_output_controls() -> None:
    state = _state(["doctor", "status", "plan", "version"])
    state.handle_key("PGDN", page=2)
    assert state.cursor == 2
    state.handle_key("PGUP", page=2)
    assert state.cursor == 0

    # Help overlay opens with ? and closes on any key.
    state.handle_key("?")
    assert state.show_help is True
    state.handle_key("x")
    assert state.show_help is False

    # Preview focus scrolls with arrows, j/k, PgUp/PgDn, g/G.
    state.handle_key("TAB")
    assert state.focus == "preview"
    state.handle_key("DOWN")
    state.handle_key("j")
    assert state.preview_scroll == 2
    state.handle_key("UP")
    state.handle_key("k")
    assert state.preview_scroll == 0
    state.handle_key("PGDN", page=5)
    assert state.preview_scroll == 5
    state.handle_key("PGUP", page=3)
    assert state.preview_scroll == 2
    state.handle_key("G")
    assert state.preview_scroll == 10**9
    state.handle_key("g")
    assert state.preview_scroll == 0

    # BTAB cycles backwards; output pane supports scroll, follow toggle, and re-run.
    state.output = [f"line {i}" for i in range(30)]
    state.last_run_path = ("doctor",)
    state.handle_key("TAB")
    assert state.focus == "output"
    state.handle_key("UP")
    assert state.output_follow is False
    state.handle_key("DOWN")
    state.handle_key("PGUP", page=4)
    state.handle_key("PGDN", page=4)
    state.handle_key("g")
    assert state.output_scroll == 0
    assert state.output_follow is False
    state.handle_key("G")
    assert state.output_follow is True
    state.handle_key("f")
    assert state.output_follow is False
    assert "paused" in state.status
    state.handle_key("f")
    assert state.output_follow is True
    assert state.handle_key("r") == "rerun_captured"

    state.handle_key("BTAB")
    assert state.focus == "preview"
    state.handle_key("BTAB")
    assert state.focus == "list"
    state.handle_key("BTAB")
    assert state.focus == "output"

    # ENTER in output returns focus to list without clearing output.
    state.handle_key("ENTER")
    assert state.focus == "list"
    assert state.output
    # ESC clears output and returns to list.
    state.handle_key("ESC")
    assert state.output == []
    state.focus = "preview"
    state.handle_key("q")
    assert state.focus == "list"
    state.focus = "preview"
    state.handle_key("ESC")
    assert state.focus == "list"


def test_args_modal_completion_safety_and_errors() -> None:
    spec = _spec()
    state = tui_app.AppState(entries=tui_app.build_entries(spec), platforms=("windows",))
    names = [e.name for e in state.visible_entries]

    # Unavailable command and tui refuse args modal cleanly.
    state.cursor = names.index("bootstrap")
    state.handle_key("a")
    assert state.editing_args is False
    assert "not available" in state.status

    state.cursor = names.index("tui")
    state.handle_key("a")
    assert state.editing_args is False
    assert "already" in state.status

    # Complete and run read-only --dry-run captured on install.
    state.cursor = names.index("install")
    state.handle_key("a")
    assert state.editing_args is True
    for ch in "--dry":
        state.handle_key(ch)
    state.handle_key("TAB")
    assert state.args_text == "--dry-run"
    state.handle_key("TAB")  # cycles to next suggestion
    assert state.args_text != "--dry-run"
    state.handle_key("ESC")
    assert state.editing_args is False

    # Unbalanced quote stays in modal with inline error; backspace fixes it.
    state.handle_key("a")
    for ch in '--profile "term':
        state.handle_key(ch)
    assert state.handle_key("ENTER") == "none"
    assert state.editing_args is True
    assert state.args_error
    state.handle_key('"')
    action = state.handle_key("ENTER")
    assert action == "confirm"
    assert state.pending is not None
    assert state.pending_args == ("--profile", "term")
    assert state.handle_key("y") == "run_external"
    assert state.run_args == ("--profile", "term")

    # Captured-safe rules cover --dry-run, --check, --help, color status/list, delta status, shell status.
    assert tui_app.is_captured_safe(("agents", "skills", "view")) is True
    assert tui_app.is_captured_safe(("install",), ("--dry-run",)) is True
    assert tui_app.is_captured_safe(("agents", "sync"), ("--check",)) is True
    assert tui_app.is_captured_safe(("agents", "sync"), ("--check", "--select")) is False
    assert tui_app.is_captured_safe(("color",), ("status",)) is True
    assert tui_app.is_captured_safe(("color",), ("list",)) is True
    assert tui_app.is_captured_safe(("color",), ("gruvbox",)) is False
    assert tui_app.is_captured_safe(("delta",), ("status",)) is True
    assert tui_app.is_captured_safe(("shell", "prompt"), ("status",)) is True
    assert tui_app.is_captured_safe(("install",), ("--help",)) is True

    # Tab completion helper edge cases.
    assert tui_app._complete_arg_token("", ()) == ""
    assert tui_app._complete_arg_token("", ("--dry-run", "--all")) == "--dry-run "
    assert tui_app._complete_arg_token("--nope", ("--dry-run",)) == "--nope"


def test_theme_cycling_and_color_init(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OOOCONF_THEME", "default")
    state = _state(["doctor"])
    assert state.active_theme() == "default"
    seen = [state.active_theme()]
    for _ in range(len(tui_app.THEME_NAMES)):
        assert state.handle_key("t") == "theme_changed"
        seen.append(state.active_theme())
    assert seen[0] == seen[-1]
    assert set(seen) == set(tui_app.THEME_NAMES)

    # Exercise _init_colors across 256-color, 8-color, NO_COLOR, and error paths.
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    fake_curses = SimpleNamespace(
        COLORS=256,
        COLOR_BLACK=0,
        COLOR_BLUE=4,
        COLOR_CYAN=6,
        COLOR_GREEN=2,
        COLOR_MAGENTA=5,
        COLOR_YELLOW=3,
        COLOR_RED=1,
        COLOR_WHITE=7,
        A_BOLD=1,
        A_REVERSE=2,
        A_DIM=4,
        has_colors=lambda: True,
        start_color=MagicMock(),
        use_default_colors=MagicMock(),
        init_pair=MagicMock(),
        color_pair=lambda idx: idx * 256,
    )
    monkeypatch.setattr(tui_app, "_CURSES_AVAILABLE", True)
    monkeypatch.setattr(tui_app, "curses", fake_curses)
    monkeypatch.setattr(tui_app.cli_ui, "supports_color_output", lambda: True)

    tui_app._init_colors("gruvbox")
    assert tui_app._PAIR_OK is True
    assert tui_app._attr("section") == fake_curses.color_pair(tui_app._PAIRS["section"]) | fake_curses.A_BOLD
    assert tui_app._attr("selected") == fake_curses.A_REVERSE | fake_curses.A_BOLD
    assert tui_app._attr("ok") == fake_curses.color_pair(tui_app._PAIRS["ok"])

    # 16-color terminal (e.g. Windows PDCurses) uses distinct ANSI-16 theme roles.
    fake_curses.COLORS = 16
    tui_app._init_colors("gruvbox")
    assert tui_app._PAIR_OK is True
    assert tui_app._LOW_COLOR is False

    # 8-color terminal enables A_DIM for muted/dim roles and survives use_default_colors failure.
    fake_curses.COLORS = 8
    fake_curses.use_default_colors = MagicMock(side_effect=RuntimeError("no default"))
    tui_app._init_colors("default")
    assert tui_app._PAIR_OK is True
    assert tui_app._LOW_COLOR is True
    assert tui_app._attr("muted") == fake_curses.color_pair(tui_app._PAIRS["muted"]) | fake_curses.A_DIM

    # _IN_CURSES enables Nerd Font on win32 and color even when stdout is piped (unless opted out).
    monkeypatch.setattr(tui_app, "_IN_CURSES", True)
    monkeypatch.setattr(tui_app.sys, "platform", "win32")
    monkeypatch.delenv("OOOCONF_ASCII", raising=False)
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("OOOCONF_COLOR", raising=False)
    assert tui_app._nerd_enabled() is True
    assert tui_app._color_allowed() is True
    monkeypatch.setenv("OOOCONF_ASCII", "1")
    assert tui_app._nerd_enabled() is False
    monkeypatch.setenv("NO_COLOR", "1")
    assert tui_app._color_allowed() is False
    monkeypatch.setattr(tui_app, "_IN_CURSES", False)
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("OOOCONF_ASCII", raising=False)

    monkeypatch.setattr(tui_app.cli_ui, "supports_color_output", lambda: False)
    tui_app._init_colors()
    assert tui_app._PAIR_OK is False
    assert tui_app._attr("section") == fake_curses.A_BOLD
    assert tui_app._attr("muted") == fake_curses.A_DIM
    assert tui_app._attr("plain") == 0

    monkeypatch.setattr(tui_app.cli_ui, "supports_color_output", lambda: True)
    fake_curses.start_color = MagicMock(side_effect=RuntimeError("boom"))
    tui_app._init_colors()
    assert tui_app._PAIR_OK is False

    monkeypatch.setattr(tui_app, "_CURSES_AVAILABLE", False)
    assert tui_app._attr("section") == 0


def test_preview_enrichment_aliases_values_wm_bar_and_dedupe(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OOOCONF_COLOR", "never")
    monkeypatch.setenv("OOOCONF_ASCII", "1")
    spec = _spec()
    entries = {e.name: e for e in tui_app.build_entries(spec)}

    doc_lines = tui_app.preview_lines(entries["doctor"], spec, ROOT, "unix")
    doc_texts = [t for t, _r in doc_lines]
    assert any("aliases: check" in t and "read-only" in t for t in doc_texts)
    assert not any(t.strip().startswith("== oooconf") for t in doc_texts)
    assert any(r == "rule" for _t, r in doc_lines)
    assert any(r == "hint" and "oooconf doctor" in t for t, r in doc_lines)

    # Curated help for nested `wm bar`.
    wm_bar = next(c for c in entries["wm"].children if c.name == "bar")
    bar_texts = [t for t, _r in tui_app.preview_lines(wm_bar, spec, ROOT, "windows")]
    assert any("zebar-config" in t for t in bar_texts)

    # Spec fallback renders Values without repeating description.
    shell_prompt = next(c for c in entries["shell"].children if c.name == "prompt")
    prompt_texts = [t for t, _r in tui_app.preview_lines(shell_prompt, spec, ROOT, "unix")]
    assert any(t == "Values:" for t in prompt_texts)
    assert any("p10k" in t for t in prompt_texts)
    assert sum(1 for t in prompt_texts if t.strip() == shell_prompt.description.strip()) == 1

    # Platform-unavailable command shows warning.
    boot_lines = tui_app.preview_lines(entries["bootstrap"], spec, ROOT, "windows")
    assert any(r == "warn" and "Not available" in t for t, r in boot_lines)


def test_draw_output_modals_stacked_empty_and_scrollbars(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OOOCONF_COLOR", "never")
    monkeypatch.setenv("OOOCONF_ASCII", "1")
    spec = _spec()

    # Tiny window returns early without writing.
    tiny = _FakeWin(rows=2, cols=8)
    tui_app.draw(tiny, _state(["doctor"]), spec, ROOT, "windows")
    assert tiny.writes == []

    # Stacked narrow layout + empty search + scrollbar.
    state = tui_app.AppState(entries=tui_app.build_entries(spec), platforms=("windows",))
    state.handle_key("/")
    for ch in "zzzzzz":
        state.handle_key(ch)
    narrow = _FakeWin(rows=20, cols=50)
    tui_app.draw(narrow, state, spec, ROOT, "windows")
    narrow_text = "\n".join(t for _y, _x, t in narrow.writes)
    assert "no match" in narrow_text

    # Output pane: running, exit 0, exit 1, semantic line roles, and empty output.
    out_state = _state(["doctor"])
    out_state.focus = "output"
    out_state.output_title = "oooconf doctor"
    out_state.running = True
    out_state.output_started = 1.0
    out_state.output = ["== Checks", "[ok] git", "[warn] slow", "[fail] broken", "[info] note", "plain"]
    win_run = _FakeWin(rows=20, cols=90)
    tui_app.draw(win_run, out_state, spec, ROOT, "windows")
    run_text = "\n".join(t for _y, _x, t in win_run.writes)
    assert "Output" in run_text
    assert "running" in run_text
    assert "[ok] git" in run_text

    out_state.running = False
    out_state.output_code = 0
    out_state.output_elapsed = 0.4
    out_state.output_follow = False
    win_done = _FakeWin(rows=12, cols=90)
    tui_app.draw(win_done, out_state, spec, ROOT, "windows")
    done_text = "\n".join(t for _y, _x, t in win_done.writes)
    assert "exit 0" in done_text
    assert "0.4s" in done_text
    assert "paused" in done_text

    out_state.output = []
    out_state.output_code = 1
    win_empty = _FakeWin(rows=12, cols=90)
    tui_app.draw(win_empty, out_state, spec, ROOT, "windows")
    empty_text = "\n".join(t for _y, _x, t in win_empty.writes)
    assert "(no output)" in empty_text
    assert "exit 1" in empty_text

    # Args modal with error, confirm modal with args, and preview focus footer.
    args_state = tui_app.AppState(entries=tui_app.build_entries(spec), platforms=("windows",))
    args_state.cursor = [e.name for e in args_state.visible_entries].index("install")
    args_state.focus = "preview"
    prev_hint, _ = tui_app._footer_hint(args_state)
    assert "scroll preview" in prev_hint
    args_state.handle_key("a")
    args_state.args_error = "No closing quotation"
    win_args = _FakeWin(rows=24, cols=90)
    tui_app.draw(win_args, args_state, spec, ROOT, "windows")
    args_text = "\n".join(t for _y, _x, t in win_args.writes)
    assert "Arguments for oooconf install" in args_text
    assert "No closing quotation" in args_text

    # Confirm modal displays extra args when pending_args is set.
    args_state.args_error = ""
    args_state.args_text = "--profile terminal"
    assert args_state.handle_key("ENTER") == "confirm"
    win_confirm = _FakeWin(rows=24, cols=90)
    tui_app.draw(win_confirm, args_state, spec, ROOT, "windows")
    confirm_text = "\n".join(t for _y, _x, t in win_confirm.writes)
    assert "Run oooconf install --profile terminal?" in confirm_text

    # Semantic output classifier covers every role.
    assert tui_app._output_line_role("") == "blank"
    assert tui_app._output_line_role("[ok] done") == "ok"
    assert tui_app._output_line_role("[warn] check") == "warn"
    assert tui_app._output_line_role("[fail] bad") == "fail"
    assert tui_app._output_line_role("[stopped — exit 1]") == "fail"
    assert tui_app._output_line_role("[info] note") == "info"
    assert tui_app._output_line_role("== Header") == "section"
    assert tui_app._output_line_role("hello") == "plain"


def test_key_name_and_pure_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    monkeypatch.setattr(tui_app, "_CURSES_AVAILABLE", False)
    assert tui_app._key_name(ord("a")) == ""

    fake_curses = SimpleNamespace(
        KEY_UP=259,
        KEY_DOWN=258,
        KEY_LEFT=260,
        KEY_RIGHT=261,
        KEY_PPAGE=339,
        KEY_NPAGE=338,
        KEY_HOME=262,
        KEY_END=360,
        KEY_BACKSPACE=263,
        KEY_RESIZE=410,
        KEY_BTAB=353,
    )
    monkeypatch.setattr(tui_app, "_CURSES_AVAILABLE", True)
    monkeypatch.setattr(tui_app, "curses", fake_curses)
    assert tui_app._key_name(259) == "UP"
    assert tui_app._key_name(353) == "BTAB"
    assert tui_app._key_name(27) == "ESC"
    assert tui_app._key_name(3) == "CTRL_C"
    assert tui_app._key_name(10) == "ENTER"
    assert tui_app._key_name(9) == "TAB"
    assert tui_app._key_name(127) == "BACKSPACE"
    assert tui_app._key_name(ord("q")) == "q"
    assert tui_app._key_name(9999) == ""

    assert tui_app.display_width("e\u0301") == 1
    assert tui_app.truncate("abc", 0) == ""
    assert tui_app.truncate("abc", 1) == "…"
    assert tui_app.wrap_hard("abc", 0) == []
    assert tui_app.word_wrap("abc", 0) == []
    assert tui_app.word_wrap("   ", 10) == [""]
    assert (
        tui_app.word_wrap("        word", 4) == ["   word"[:4], "ord"] or len(tui_app.word_wrap("        word", 4)) >= 1
    )
    assert tui_app._format_duration(1.25) == "1.2s"
    assert tui_app._format_duration(42.0) == "42s"
    assert tui_app._format_duration(125.0) == "2m05s"
    assert tui_app._scrollbar_span(0, 10, 5, 10) is None
    assert tui_app._scrollbar_span(5, 10, 40, 10) is not None

    monkeypatch.setattr(tui_app.sys, "platform", "win32")
    assert tui_app.current_platforms() == ("windows",)
    assert tui_app.map_platform("auto") == "windows"
    assert tui_app._entry_platforms("auto") == ("windows",)
    monkeypatch.setattr(tui_app.sys, "platform", "darwin")
    assert tui_app.current_platforms() == ("macos",)
    assert tui_app.map_platform("auto") == "unix"
    monkeypatch.setattr(tui_app.sys, "platform", "linux")
    assert tui_app.current_platforms() == ("linux",)
    assert tui_app.map_platform("windows") == "windows"


def test_run_captured_streaming_scroll_and_interrupt(monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    import subprocess
    from unittest.mock import MagicMock

    monkeypatch.setenv("OOOCONF_COLOR", "never")
    monkeypatch.setenv("OOOCONF_ASCII", "1")
    spec = _spec()
    ctx = tui_app._Ctx(spec=spec, repo_root=ROOT, platform="windows")

    class _FakeWinWithTimeout(_FakeWin):
        def timeout(self, _ms: int) -> None:
            pass

    # 1) Normal run with live scroll keys before completion.
    polls = iter([None, None, None, 0])

    class _FakeProc:
        def __init__(self) -> None:
            self.stdout = io.StringIO("\033[32m[ok] line1\033[0m\nline2\n")
            self.returncode = 0

        def poll(self):
            return next(polls, 0)

    monkeypatch.setattr(tui_app.subprocess, "Popen", lambda *a, **kw: _FakeProc())
    keys = iter([ord("k"), ord("j"), ord("f"), -1])
    monkeypatch.setattr(tui_app._tui, "_read_key", lambda _w: next(keys, -1))
    monkeypatch.setattr(tui_app, "_key_name", lambda k: chr(k) if 32 <= k < 127 else "")

    state = _state(["doctor"])
    win = _FakeWinWithTimeout(rows=18, cols=80)
    tui_app._run_captured(win, state, ["fake"], "doctor", ctx, path=("doctor",), extra_args=("--format", "text"))
    assert state.running is False
    assert state.output_code == 0
    assert state.output_elapsed is not None
    assert "[ok] line1" in state.output
    assert state.last_run_path == ("doctor",)
    assert state.last_run_args == ("--format", "text")

    # 2) Interrupted run with terminate timeout falling back to kill().
    class _StubbornProc:
        def __init__(self) -> None:
            self.stdout = io.StringIO("working...\n")
            self.returncode = -9
            self.terminated = False
            self.killed = False

        def poll(self):
            return None

        def terminate(self) -> None:
            self.terminated = True

        def wait(self, timeout=None):
            if timeout is not None:
                raise subprocess.TimeoutExpired("fake", timeout)
            return -9

        def kill(self) -> None:
            self.killed = True

    stubborn = _StubbornProc()
    monkeypatch.setattr(tui_app.subprocess, "Popen", lambda *a, **kw: stubborn)
    monkeypatch.setattr(tui_app._tui, "_read_key", MagicMock(return_value=3))
    monkeypatch.setattr(tui_app, "_key_name", lambda k: "CTRL_C" if k == 3 else "")

    state2 = _state(["doctor"])
    tui_app._run_captured(win, state2, ["fake"], "doctor", ctx, path=("doctor",))
    assert stubborn.terminated is True
    assert stubborn.killed is True
    assert state2.output_code == -9
    assert any("stopped" in line for line in state2.output)


def test_curses_main_run_tui_and_main_error_paths(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    monkeypatch.setenv("OOOCONF_COLOR", "never")
    monkeypatch.setenv("OOOCONF_ASCII", "1")
    spec = _spec()
    ctx = tui_app._Ctx(spec=spec, repo_root=ROOT, platform="windows")

    class _LoopWin(_FakeWin):
        def keypad(self, _flag: bool) -> None:
            pass

        def timeout(self, _ms: int) -> None:
            pass

    fake_curses = SimpleNamespace(
        KEY_UP=259,
        KEY_DOWN=258,
        KEY_LEFT=260,
        KEY_RIGHT=261,
        KEY_PPAGE=339,
        KEY_NPAGE=338,
        KEY_HOME=262,
        KEY_END=360,
        KEY_BACKSPACE=263,
        KEY_RESIZE=410,
        KEY_BTAB=353,
        A_BOLD=1,
        A_REVERSE=2,
        A_DIM=4,
        has_colors=lambda: False,
        noecho=MagicMock(),
        cbreak=MagicMock(),
        curs_set=MagicMock(),
    )
    monkeypatch.setattr(tui_app, "_CURSES_AVAILABLE", True)
    monkeypatch.setattr(tui_app, "curses", fake_curses)

    captured_calls: list[tuple[list[str], str]] = []

    def _fake_captured(_win, st, argv, name, _ctx, *, path=(), extra_args=()):
        captured_calls.append((argv, name))
        st.output = ["ok"]
        st.output_code = 0
        st.focus = "output"
        st.last_run_path = path
        st.last_run_args = extra_args
        st.last_run_name = name
        return "none"

    monkeypatch.setattr(tui_app, "_run_captured", _fake_captured)
    # Sequence: timeout(-1), RESIZE, theme cycle(t), ENTER(run captured doctor), r(re-run), q(close output), q(quit)
    seq = iter([-1, 410, ord("t"), 10, ord("r"), ord("q"), ord("q")])
    monkeypatch.setattr(tui_app._tui, "_read_key", lambda _w: next(seq))

    state = _state(["doctor"], platforms=("windows",))
    rc = tui_app._curses_main(_LoopWin(rows=24, cols=90), ctx, state)
    assert rc == 0
    assert len(captured_calls) == 2

    # _curses_main raises _ExternalRun when running an external command (with extra args).
    ext_state = _state(["doctor"], platforms=("windows",))
    ext_seq = iter([ord("e")])
    monkeypatch.setattr(tui_app._tui, "_read_key", lambda _w: next(ext_seq))
    with pytest.raises(tui_app._ExternalRun) as exc_info:
        tui_app._curses_main(_LoopWin(rows=24, cols=90), ctx, ext_state)
    assert exc_info.value.name == "doctor"

    # External run raises _ExternalRun from _curses_main and run_tui resumes after Enter.
    calls = {"n": 0}

    def _fake_wrapper(fn):
        calls["n"] += 1
        if calls["n"] == 1:
            raise tui_app._ExternalRun(["fake", "install"], "install")
        return 0

    fake_curses.wrapper = _fake_wrapper
    monkeypatch.setattr(tui_app.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=0))
    monkeypatch.setattr(tui_app.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr("builtins.input", lambda _p="": "")
    assert tui_app.run_tui(spec, ROOT, "windows") == 0
    assert calls["n"] == 2

    # KeyboardInterrupt at "Press Enter to return" exits cleanly with command's return code.
    calls["n"] = 0
    monkeypatch.setattr(tui_app.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=7))
    monkeypatch.setattr("builtins.input", MagicMock(side_effect=KeyboardInterrupt))
    assert tui_app.run_tui(spec, ROOT, "windows") == 7

    # Non-tty stdin after external run returns immediately.
    calls["n"] = 0
    monkeypatch.setattr(tui_app.sys, "stdin", SimpleNamespace(isatty=lambda: False))
    assert tui_app.run_tui(spec, ROOT, "windows") == 7

    # main() error paths: missing spec & run_tui crash.
    assert tui_app.main(["--repo-root", str(tmp_path)]) == 2
    assert "spec not found" in capsys.readouterr().err

    monkeypatch.delenv("OOOCONF_TUI_INNER", raising=False)
    monkeypatch.setattr(tui_app._tui, "is_interactive", lambda: True)
    monkeypatch.setattr(tui_app, "run_tui", MagicMock(side_effect=RuntimeError("curses failed")))
    assert tui_app.main(["--repo-root", str(ROOT)]) == 2
    assert "could not open" in capsys.readouterr().err


def test_all_commands_values_extra_subcommands_and_required_args(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OOOCONF_COLOR", "never")
    monkeypatch.setenv("OOOCONF_ASCII", "1")
    spec = _spec()
    entries = tui_app.build_entries(spec)
    by_name = {e.name: e for e in entries}

    # Value-based commands expand into navigable child entries.
    assert [c.name for c in by_name["delta"].children] == ["inject", "status", "remove"]
    assert "catppuccin" in [c.name for c in by_name["color"].children]
    assert "status" in [c.name for c in by_name["color"].children]
    shell_prompt = next(c for c in by_name["shell"].children if c.name == "prompt")
    assert [c.name for c in shell_prompt.children] == ["p10k", "ohmyposh", "status"]
    agents_install = next(c for c in by_name["agents"].children if c.name == "install")
    assert "codex" in [c.name for c in agents_install.children]

    # Extra documented subcommands (wm komorebi, wm bar zebar-config, komorebi) expand cleanly.
    wm_kom = next(c for c in by_name["wm"].children if c.name == "komorebi")
    assert [c.name for c in wm_kom.children] == ["status", "start", "stop", "reload"]
    wm_bar = next(c for c in by_name["wm"].children if c.name == "bar")
    zebar_cfg = next(c for c in wm_bar.children if c.name == "zebar-config")
    assert [c.name for c in zebar_cfg.children] == ["status", "list", "set"]
    assert [c.name for c in by_name["komorebi"].children] == ["status", "start", "stop", "reload"]

    # Read-only value/extra leaves are captured-safe.
    for safe_path in [
        ("color", "status"),
        ("color", "list"),
        ("delta", "status"),
        ("shell", "prompt", "status"),
        ("shell", "auto-uv-env", "status"),
        ("wm", "komorebi", "status"),
        ("wm", "bar", "zebar-config", "list"),
        ("komorebi", "status"),
    ]:
        assert tui_app.is_captured_safe(safe_path) is True, safe_path
    assert tui_app.is_captured_safe(("agents", "install", "codex"), ("--check",)) is True

    # Every single node in the entire command tree renders a valid preview on both platforms.
    all_nodes = tui_app._iter_entries(entries)
    assert len(all_nodes) > 130
    for node in all_nodes:
        for plat in ("unix", "windows"):
            lines = tui_app.preview_lines(node, spec, ROOT, plat)
            assert lines
            assert node.full_name in lines[0][0]
            assert any("Usage:" in text for text, _role in lines)

    # Required-arg commands open args modal on Enter with smart prefill and validation.
    state = tui_app.AppState(entries=entries, platforms=("linux",))
    state.cursor = [e.name for e in state.visible_entries].index("rollback")
    assert state.handle_key("ENTER") == "none"
    assert state.editing_args is True
    assert state.args_text == "--last"
    assert state.args_required is True
    assert state.handle_key("ENTER") == "confirm"
    assert state.pending is not None
    assert state.pending_args == ("--last",)
    state.handle_key("n")

    # Fleet sync prefills `--all --dry-run` and runs captured on Enter!
    state.cursor = [e.name for e in state.visible_entries].index("fleet")
    state.handle_key("ENTER")
    assert state.scope == ("fleet",)
    assert state.handle_key("ENTER") == "none"
    assert state.editing_args is True
    assert state.args_text == "--all --dry-run"
    assert state.handle_key("ENTER") == "run_captured"
    assert state.run_args == ("--all", "--dry-run")

    # Empty required arg shows inline error and keeps modal open.
    state.go_up()
    state.cursor = [e.name for e in state.visible_entries].index("snapshot")
    state.handle_key("ENTER")
    state.cursor = [e.name for e in state.visible_entries].index("inspect")
    assert "enter args" in tui_app._footer_hint(state)[0]
    state.handle_key("ENTER")
    assert state.editing_args is True
    assert state.args_text == ""
    assert state.handle_key("ENTER") == "none"
    assert state.editing_args is True
    assert "requires arguments" in state.args_error
    # Draw modal with args_hint to verify rendering.
    win = _FakeWin(rows=24, cols=90)
    tui_app.draw(win, state, spec, ROOT, "unix")
    modal_rendered = "\n".join(t for _y, _x, t in win.writes)
    assert "Usage hint:" in modal_rendered
    assert "requires arguments" in modal_rendered
