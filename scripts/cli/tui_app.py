#!/usr/bin/env python3
"""oooconf TUI dashboard: every command in one keyboard-driven screen.

Layout (Operate mode — scan, filter, act, watch output)::

    oooconf ── control center                    catppuccin · windows  12:03
    COMMANDS                │  <icon> doctor
    SETUP                   │  Run structured health checks
      bootstrap ·unix       │  [linux macos windows]  oooconf.doctor
      install               │  ─────────────────────
    INSPECT & VALIDATE      │  Usage: oooconf doctor ...
      ▸ doctor              │
    ↑↓ navigate · / filter · ⏎ run · e terminal · ? help · q quit

Read-only commands (doctor/status/plan/dry-run/version) run captured into
the preview pane with a live spinner; everything mutating or prompting runs
in the real terminal (curses suspends, the command inherits the tty, then
the TUI exits with its exit code). Destructive commands ask first.

Non-interactive use is untouched: without a tty, `--list` prints plain rows
and a bare launch prints a hint — pipes and `--format json` stay byte-stable.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import queue
import re
import subprocess
import sys
import threading
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import cli_ui  # noqa: E402
import tui as _tui  # noqa: E402
from oooconf_cli_spec import CliSpec, load_cli_spec  # noqa: E402
from render_help import MAIN_GROUPS, render_command  # noqa: E402

curses: Any
try:
    import curses as _curses

    curses = _curses
    _CURSES_AVAILABLE = True
except ImportError:  # pragma: no cover - exercised via monkeypatch in tests
    curses = None
    _CURSES_AVAILABLE = False

SPEC_REL_PATH = Path("scripts/cli/oooconf-cli-spec.toml")
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")

# Read-only commands whose output is safe to capture into the pane.
CAPTURED_SAFE = frozenset({"doctor", "status", "plan", "dry-run", "version"})
# Commands that change files/state or prompt: confirm, then run in terminal.
DESTRUCTIVE = frozenset(
    {
        "bootstrap",
        "install",
        "deps",
        "update",
        "delete",
        "remove",
        "apply",
        "rollback",
        "lock",
        "update-pins",
        "completions",
        "link",
        "secrets",
        "env",
        "shell",
        "color",
        "delta",
        "agents",
        "fleet",
        "wm",
        "komorebi",
        "snapshot",
        "minimal",
    }
)
SPINNER_FRAMES = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")
ASCII_SPINNER_FRAMES = ("|", "/", "-", "\\")


class _ExternalRun(Exception):
    """Raised inside curses to run a command with the real terminal."""

    def __init__(self, argv: list[str], name: str) -> None:
        super().__init__(name)
        self.argv = argv
        self.name = name


@dataclass(frozen=True)
class Entry:
    name: str
    description: str
    handler_id: str
    platforms: tuple[str, ...]
    group: str


@dataclass(frozen=True)
class Rect:
    x: int
    y: int
    w: int
    h: int


def current_platforms() -> tuple[str, ...]:
    if sys.platform == "win32":
        return ("windows",)
    if sys.platform == "darwin":
        return ("macos",)
    return ("linux",)


def entry_applicable(entry: Entry, platforms: tuple[str, ...]) -> bool:
    return any(p in entry.platforms for p in platforms)


def build_entries(spec: CliSpec) -> list[Entry]:
    """Canonical commands in MAIN_GROUPS order, leftovers under Other."""
    group_of: dict[str, str] = {}
    for _icon, title, names in MAIN_GROUPS:
        for name in names:
            group_of.setdefault(name, title)
    entries: list[Entry] = []
    for name, cmd in spec.commands.items():
        if cmd.alias_for is not None or name in {"help"}:
            continue
        entries.append(
            Entry(
                name=name,
                description=cmd.description,
                handler_id=cmd.handler_id,
                platforms=cmd.platforms,
                group=group_of.get(name, "Other"),
            )
        )
    group_rank = {title: i for i, (_icon, title, _names) in enumerate(MAIN_GROUPS)}
    member_rank = {name: i for _icon, _title, names in MAIN_GROUPS for i, name in enumerate(names)}
    spec_order = {name: i for i, name in enumerate(spec.commands)}
    entries.sort(
        key=lambda e: (
            group_rank.get(e.group, len(group_rank)),
            member_rank.get(e.name, 1000 + spec_order.get(e.name, 0)),
        )
    )
    return entries


def _subsequence_score(query: str, text: str) -> int | None:
    """Fuzzy score: prefix/substring/word-boundary bonuses, subsequence floor."""
    q, t = query.lower(), text.lower()
    if not q:
        return 0
    if t == q:
        return 100
    if t.startswith(q):
        return 80 + len(q)
    idx = t.find(q)
    if idx >= 0:
        bonus = 20 if idx == 0 or t[idx - 1] in "-_ " else 0
        return 50 + bonus + max(0, 10 - idx)
    pos = 0
    score = 0
    for ch in t:
        if pos < len(q) and ch == q[pos]:
            score += 2
            pos += 1
    return score if pos == len(q) else None


def fuzzy_score(query: str, entry: Entry) -> int | None:
    best = _subsequence_score(query, entry.name)
    desc = _subsequence_score(query, entry.description)
    if desc is not None:
        desc = desc // 2
    if best is None:
        return desc
    return best if desc is None else max(best, desc)


def filter_entries(entries: list[Entry], query: str) -> list[Entry]:
    if not query.strip():
        return list(entries)
    scored = [(fuzzy_score(query, e), i, e) for i, e in enumerate(entries)]
    kept = [(s, i, e) for s, i, e in scored if s is not None]
    kept.sort(key=lambda item: (-item[0], item[1]))
    return [e for _s, _i, e in kept]


def display_width(text: str) -> int:
    width = 0
    for ch in text:
        if unicodedata.combining(ch):
            continue
        width += 2 if unicodedata.east_asian_width(ch) in {"W", "F"} else 1
    return width


def truncate(text: str, width: int) -> str:
    if width <= 0:
        return ""
    if display_width(text) <= width:
        return text
    if width == 1:
        return "…"
    out: list[str] = []
    used = 0
    for ch in text:
        w = display_width(ch)
        if used + w > width - 1:
            break
        out.append(ch)
        used += w
    return "".join(out) + "…"


def wrap_hard(text: str, width: int) -> list[str]:
    if width <= 0:
        return []
    lines: list[str] = []
    current = ""
    for ch in text:
        if ch == "\n":
            lines.append(current)
            current = ""
        elif display_width(current + ch) > width and current:
            lines.append(current)
            current = ch
        else:
            current += ch
    lines.append(current)
    return lines


def word_wrap(text: str, width: int) -> list[str]:
    """Greedy word wrap preserving leading indent; overlong words hard-break."""
    if width <= 0:
        return []
    if not text.strip():
        return [""]
    indent = text[: len(text) - len(text.lstrip())]
    if len(indent) >= width:
        indent = indent[: max(0, width - 1)]
    avail = max(1, width - len(indent))
    words = text.split()
    lines: list[str] = []
    current = indent
    for word in words:
        chunks: list[str] = []
        while display_width(word) > avail:
            head = truncate(word, avail + 1)[:-1]
            chunks.append(head)
            word = word[len(head) :]
        for chunk in [*chunks, word]:
            candidate = indent + chunk if current == indent else f"{current} {chunk}"
            if display_width(candidate) <= width or current == indent:
                current = candidate
            else:
                lines.append(current)
                current = indent + chunk
    lines.append(current)
    return lines


def compute_layout(cols: int, rows: int) -> tuple[Rect, Rect, Rect, Rect]:
    """(header, sidebar, preview, footer). Stacked below 64 columns."""
    header = Rect(0, 0, cols, 1)
    footer = Rect(0, max(0, rows - 1), cols, 1)
    body_h = max(1, rows - 2)
    if cols < 64 or body_h < 6:
        side_h = max(2, body_h // 2)
        sidebar = Rect(0, 1, cols, side_h)
        preview = Rect(0, 1 + side_h, cols, max(1, body_h - side_h))
    else:
        side_w = min(40, max(26, cols // 3))
        sidebar = Rect(0, 1, side_w, body_h)
        preview = Rect(side_w, 1, cols - side_w, body_h)
    return header, sidebar, preview, footer


def build_command_argv(name: str, repo_root: Path, platform: str) -> list[str]:
    if platform == "windows":
        return [
            "pwsh",
            "-NoProfile",
            "-File",
            str(repo_root / "scripts/setup/ooodnakov.ps1"),
            name,
        ]
    return ["bash", str(repo_root / "scripts/setup/ooodnakov.sh"), name]


def strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


@dataclass
class AppState:
    entries: list[Entry]
    platforms: tuple[str, ...] = field(default_factory=current_platforms)
    cursor: int = 0
    query: str = ""
    filtering: bool = False
    focus: str = "list"  # list | preview | output
    preview_scroll: int = 0
    output_scroll: int = 0
    output_follow: bool = True
    output: list[str] = field(default_factory=list)
    output_title: str = ""
    output_code: int | None = None
    running: bool = False
    pending: Entry | None = None
    pending_action: str = ""
    show_help: bool = False
    status: str = ""
    list_offset: int = 0

    @property
    def filtered(self) -> list[Entry]:
        return filter_entries(self.entries, self.query)

    @property
    def current(self) -> Entry | None:
        items = self.filtered
        if not items:
            return None
        return items[min(self.cursor, len(items) - 1)]

    def _clamp_cursor(self) -> None:
        items = self.filtered
        self.cursor = max(0, min(self.cursor, len(items) - 1)) if items else 0

    def _decide_run(self, entry: Entry, external: bool) -> str:
        if not entry_applicable(entry, self.platforms):
            self.status = f"{entry.name} is not available on this platform"
            return "none"
        if entry.name == "tui":
            self.status = "already in the TUI"
            return "none"
        if entry.name in DESTRUCTIVE:
            self.pending = entry
            self.pending_action = "run_external"
            return "confirm"
        if external or entry.name not in CAPTURED_SAFE:
            return "run_external"
        return "run_captured"

    def handle_key(self, key: str, page: int = 10) -> str:
        """Mutate state for one normalized key; return an action token."""
        self._clamp_cursor()
        if self.show_help:
            self.show_help = False
            return "none"
        if self.pending is not None:
            if key in {"y", "Y", "ENTER"}:
                action, self.pending = self.pending_action, None
                self.pending_action = ""
                return action
            if key in {"n", "N", "ESC"}:
                self.status = f"cancelled: {self.pending.name}"
                self.pending = None
                self.pending_action = ""
            return "none"

        if self.filtering:
            if key == "ENTER":
                self.filtering = False
            elif key == "ESC":
                self.filtering = False
                self.query = ""
                self.cursor = 0
            elif key == "BACKSPACE":
                self.query = self.query[:-1]
                self.cursor = 0
            elif key in {"UP", "DOWN", "PGUP", "PGDN"}:
                pass  # handled by movement below
            elif len(key) == 1 and key.isprintable():
                self.query += key
                self.cursor = 0
                return "none"
            else:
                return "none"
            if key not in {"UP", "DOWN", "PGUP", "PGDN"}:
                return "none"

        items = self.filtered
        if key in {"UP", "k"} and self.focus == "list":
            self.cursor = max(0, self.cursor - 1)
        elif key in {"DOWN", "j"} and self.focus == "list":
            self.cursor = min(len(items) - 1, self.cursor + 1) if items else 0
        elif key == "PGUP":
            if self.focus == "list":
                self.cursor = max(0, self.cursor - page)
            elif self.focus == "preview":
                self.preview_scroll = max(0, self.preview_scroll - page)
            else:
                self.output_scroll = max(0, self.output_scroll - page)
                self.output_follow = False
        elif key == "PGDN":
            if self.focus == "list":
                self.cursor = min(len(items) - 1, self.cursor + page) if items else 0
            elif self.focus == "preview":
                self.preview_scroll += page
            else:
                self.output_scroll += page
        elif key in {"g", "HOME"}:
            if self.focus == "list":
                self.cursor = 0
            elif self.focus == "preview":
                self.preview_scroll = 0
            else:
                self.output_scroll = 0
                self.output_follow = False
        elif key in {"G", "END"}:
            if self.focus == "list":
                self.cursor = len(items) - 1 if items else 0
            elif self.focus == "preview":
                self.preview_scroll = 10**9
            else:
                self.output_follow = True
        elif key in {"j"} and self.focus != "list":
            self._scroll_by(1)
        elif key in {"k"} and self.focus != "list":
            self._scroll_by(-1)
        elif key == "TAB":
            if self.focus == "list":
                self.focus = "preview"
            elif self.focus == "preview" and self.output:
                self.focus = "output"
            else:
                self.focus = "list"
        elif key == "/" and self.focus == "list":
            self.filtering = True
        elif key == "?":
            self.show_help = True
        elif key == "ENTER":
            entry = self.current
            if self.focus == "output" and self._in_output():
                self.focus = "list"
            elif entry is not None:
                return self._decide_run(entry, external=False)
        elif key in {"e", "E"}:
            entry = self.current
            if entry is not None and self.focus != "output":
                return self._decide_run(entry, external=True)
        elif key == "ESC":
            if self._in_output():
                self.focus = "list"
                self.output.clear()
                self.output_code = None
            elif self.focus != "list":
                self.focus = "list"
        elif key == "q":
            if self._in_output():
                self.focus = "list"
                self.output.clear()
                self.output_code = None
            elif self.focus != "list":
                self.focus = "list"
            else:
                return "quit"
        self._clamp_cursor()
        return "none"

    def _in_output(self) -> bool:
        return self.focus == "output" or bool(self.output)

    def _scroll_by(self, delta: int) -> None:
        if self.focus == "preview":
            self.preview_scroll = max(0, self.preview_scroll + delta)
        elif self.focus == "output":
            self.output_scroll = max(0, self.output_scroll + delta)
            if delta < 0:
                self.output_follow = False


def preview_lines(entry: Entry, spec: CliSpec, repo_root: Path, platform: str) -> list[tuple[str, str]]:
    """(text, role) lines for the preview pane: identity, badges, help body."""
    lines: list[tuple[str, str]] = [
        (f"{cli_ui.cmd_icon(entry.name)}  oooconf {entry.name}", "title"),
        (entry.description, "desc"),
        (
            f"[{' '.join(entry.platforms)}]   {entry.handler_id}   · {entry.group}",
            "badge",
        ),
        ("", "blank"),
    ]
    if not entry_applicable(
        entry,
        current_platforms() if platform == "auto" else ("windows",) if platform == "windows" else ("linux", "macos"),
    ):
        lines.append((f"Not available on this platform ({'/'.join(entry.platforms)} only).", "warn"))
        lines.append(("", "blank"))
    body = render_command(spec, entry.name, repo_root, platform=platform) or ""
    body_lines = strip_ansi(body).splitlines()
    # render_command prepends its own `oooconf <name>` section header (2 lines).
    if len(body_lines) >= 2 and body_lines[0].strip().startswith("oooconf"):
        body_lines = body_lines[2:]
    for line in body_lines:
        if line.startswith("Usage:"):
            lines.append((line, "usage"))
        elif line.rstrip(":").rstrip() in {
            "Examples",
            "Options",
            "Subcommands",
            "Modes",
            "Values",
            "Environment overrides",
        } or (line.endswith(":") and line[:1].isupper() and len(line) < 32):
            lines.append((line, "heading"))
        else:
            lines.append((line, "plain"))
    return lines


# --------------------------------------------------------------------------- #
# Curses rendering (thin shell over the pure state above)
# --------------------------------------------------------------------------- #

_PAIR_OK = False
_PAIRS: dict[str, int] = {}

# Render role -> palette role from cli_ui.THEME_COLORS.
_ROLE_COLORS = {
    "section": "section",
    "title": "section",
    "heading": "section",
    "header": "section",
    "usage": "info",
    "info": "info",
    "ok": "ok",
    "warn": "warn",
    "fail": "fail",
    "muted": "muted",
    "badge": "muted",
    "desc": "muted",
    "group": "muted",
    "hint": "hint",
}
_BOLD_ROLES = frozenset({"section", "title", "heading", "usage", "header"})
_DIM_ROLES = frozenset({"badge", "desc", "group", "muted", "hint"})


def _palette_roles(palette: dict[str, int] | None = None) -> dict[str, int]:
    """Resolve the roles the TUI colors straight from the active theme palette."""
    palette = cli_ui._theme_palette() if palette is None else palette
    fallback = cli_ui.THEME_COLORS["default"]
    return {
        role: int(palette.get(role, fallback[role]))
        for role in ("section", "info", "ok", "warn", "fail", "muted", "hint")
    }


def _init_colors() -> None:
    global _PAIR_OK, _PAIRS
    _PAIRS = {}
    _PAIR_OK = False
    if not _CURSES_AVAILABLE or not curses.has_colors():
        return
    if not cli_ui.supports_color_output():
        return
    try:
        curses.start_color()
        curses.use_default_colors()
        if curses.COLORS < 256:
            roles = {
                "section": curses.COLOR_CYAN,
                "info": curses.COLOR_CYAN,
                "ok": curses.COLOR_GREEN,
                "warn": curses.COLOR_YELLOW,
                "fail": curses.COLOR_RED,
                "muted": curses.COLOR_WHITE,
                "hint": curses.COLOR_CYAN,
            }
        else:
            roles = _palette_roles()
        for i, (role, color) in enumerate(roles.items(), start=1):
            curses.init_pair(i, int(color), -1)
            _PAIRS[role] = i
        _PAIR_OK = True
    except Exception:
        _PAIR_OK = False
        _PAIRS = {}


def _attr(role: str) -> int:
    if not _CURSES_AVAILABLE:
        return 0
    bold = curses.A_BOLD
    if role == "selected":
        # Terminal-native inversion: follows whatever fg/bg the user's theme uses.
        return curses.A_REVERSE | bold
    mapped = _ROLE_COLORS.get(role)
    if _PAIR_OK and mapped in _PAIRS:
        attr = curses.color_pair(_PAIRS[mapped])
        return attr | bold if role in _BOLD_ROLES else attr
    if role in _BOLD_ROLES:
        return bold
    if role in _DIM_ROLES:
        return getattr(curses, "A_DIM", 0)
    return 0


def _add(win: Any, y: int, x: int, text: str, attr: int = 0, width: int | None = None) -> None:
    if width is not None:
        text = truncate(text, width)
    if not text:
        return
    with contextlib.suppress(Exception):
        win.addstr(y, x, text, attr)


def _pad(text: str, width: int) -> str:
    missing = width - display_width(text)
    return text + " " * missing if missing > 0 else text


def _sidebar_rows(state: AppState) -> list[tuple[str, Entry | str, int]]:
    """(kind, payload, entry_index) — group headers carry no cursor stop."""
    rows: list[tuple[str, Entry | str, int]] = []
    last_group = ""
    for idx, entry in enumerate(state.filtered):
        if not state.query and entry.group != last_group:
            rows.append(("group", entry.group.upper(), -1))
            last_group = entry.group
        rows.append(("entry", entry, idx))
    return rows


def _draw_modal(win: Any, cols: int, rows: int, lines: list[tuple[str, str]], width: int) -> None:
    height = len(lines) + 2
    w = min(width, max(10, cols - 4))
    h = min(height, max(3, rows - 2))
    x = max(0, (cols - w) // 2)
    y = max(0, (rows - h) // 2)
    box = cli_ui.supports_nerd_font_output()
    tl, tr, bl, br = ("╭", "╮", "╰", "╯") if box else ("+", "+", "+", "+")
    horiz, vert = ("─", "│") if box else ("-", "|")
    for i in range(1, h - 1):
        _add(win, y + i, x, " " * w, 0, w)
    _add(win, y, x, tl + horiz * max(0, w - 2) + tr, _attr("section"), w)
    for i in range(1, h - 1):
        _add(win, y + i, x, vert, _attr("muted"))
        _add(win, y + i, x + w - 1, vert, _attr("muted"))
    _add(win, y + h - 1, x, bl + horiz * max(0, w - 2) + br, _attr("section"), w)
    for i, (text, role) in enumerate(lines[: h - 2]):
        _add(win, y + 1 + i, x + 2, text, _attr(role), w - 4)


HELP_LINES: tuple[tuple[str, str], ...] = (
    ("Keys", "title"),
    ("  ↑ ↓ / j k    move · PgUp PgDn · g G top/bottom", "plain"),
    ("  /            fuzzy filter (type, Enter done, Esc clear)", "plain"),
    ("  Tab          focus preview / output pane", "plain"),
    ("  Enter        run — read-only here, mutating in terminal", "plain"),
    ("  e            run in terminal immediately", "plain"),
    ("  ?            this help · q / Esc back · Ctrl-C stop run", "plain"),
    ("", "blank"),
    ("Theme: OOOCONF_THEME · Icons: OOOCONF_ASCII=1 · No color: NO_COLOR", "muted"),
)


def draw(win: Any, state: AppState, spec: CliSpec, repo_root: Path, platform: str) -> None:
    rows, cols = win.getmaxyx()
    if rows < 3 or cols < 10:
        return
    header, sidebar, preview, footer = compute_layout(cols, rows)
    theme_key = os.environ.get("OOOCONF_THEME", "default").lower()
    theme = theme_key if theme_key in cli_ui.THEME_COLORS else "default"
    now = time.strftime("%H:%M")
    plat = state.platforms[0]
    left = " oooconf — control center"
    right = f"{theme} · {plat} {now} "
    title_w = min(display_width(left), cols)
    avail = cols - title_w
    win.erase()
    _add(win, header.y, 0, left, _attr("section"), title_w)
    if avail >= 4:
        right_w = min(display_width(right), avail - 1)
        _add(win, header.y, cols - right_w, right, _attr("muted"), right_w)

    # Sidebar
    _add(win, sidebar.y, sidebar.x + 1, "COMMANDS", _attr("muted"), sidebar.w - 1)
    shown = state.filtered
    count = f"{len(shown)}/{len(state.entries)}"
    _add(win, sidebar.y, sidebar.x + max(0, sidebar.w - display_width(count) - 2), count, _attr("muted"))
    row_y = sidebar.y + 1
    if state.query or state.filtering:
        prompt = f"/{state.query}" + ("▌" if state.filtering else "")
        _add(win, row_y, sidebar.x + 1, prompt, _attr("info"), sidebar.w - 1)
        row_y += 1
    body_rows = _sidebar_rows(state)
    visible_h = max(1, sidebar.y + sidebar.h - row_y)
    cursor_row = next((i for i, r in enumerate(body_rows) if r[2] == state.cursor), 0)
    state.list_offset = max(0, min(state.list_offset, max(0, len(body_rows) - visible_h)))
    if cursor_row < state.list_offset:
        state.list_offset = cursor_row
    elif cursor_row >= state.list_offset + visible_h:
        state.list_offset = cursor_row - visible_h + 1
    for slot in range(visible_h):
        i = state.list_offset + slot
        if i >= len(body_rows):
            break
        kind, payload, idx = body_rows[i]
        y = row_y + slot
        if kind == "group":
            _add(win, y, sidebar.x + 1, str(payload), _attr("group"), sidebar.w - 1)
            continue
        assert isinstance(payload, Entry)
        entry = payload
        selected = idx == state.cursor and state.focus == "list"
        dim = not entry_applicable(entry, state.platforms)
        marker = "▸ " if idx == state.cursor else "  "
        suffix = "" if not dim else f" ·{entry.platforms[0]}"
        text = f"{marker}{cli_ui.cmd_icon(entry.name)} {entry.name}{suffix}"
        if selected:
            _add(win, y, sidebar.x, _pad(" " + text, sidebar.w), _attr("selected"), sidebar.w)
        else:
            _add(win, y, sidebar.x + 1, text, _attr("muted" if dim else "plain"), sidebar.w - 1)
    if not shown:
        _add(win, row_y, sidebar.x + 1, "no match — Esc clears filter", _attr("warn"), sidebar.w - 1)

    # Divider + preview / output
    if preview.x > sidebar.x + sidebar.w - 1 and cols >= 64:
        for y in range(sidebar.y, sidebar.y + sidebar.h):
            _add(win, y, preview.x - 1, "│" if cli_ui.supports_nerd_font_output() else "|", _attr("muted"))
    px = preview.x + (0 if preview.x == sidebar.x else 1)
    pw = max(1, preview.w - (1 if preview.x == sidebar.x else 2))
    if state._in_output() and (state.output or state.running):
        _draw_output(win, state, px, preview.y, pw, preview.h)
    else:
        current = state.current
        if current is not None:
            _draw_preview(win, state, current, spec, repo_root, platform, px, preview.y, pw, preview.h)

    # Footer
    if state.filtering:
        hint = f" filter: /{state.query}▌   Enter done · Esc clear · ↑↓ move "
    elif state.running:
        hint = " running… · Ctrl-C stop "
    elif state.status:
        hint = f" {state.status} "
    else:
        hint = " ↑↓ navigate · / filter · ⏎ run · e terminal · Tab pane · ? help · q quit "
    _add(win, footer.y, 0, _pad(hint, cols), _attr("muted"), cols)

    if state.show_help:
        _draw_modal(win, cols, rows, list(HELP_LINES), 72)
    if state.pending is not None:
        _draw_modal(
            win,
            cols,
            rows,
            [
                (f"Run {state.pending.name}?", "title"),
                ("", "blank"),
                ("This changes files or state and will run in", "plain"),
                ("your terminal (prompts included).", "plain"),
                ("", "blank"),
                ("  y / Enter   run      n / Esc   cancel", "warn"),
            ],
            52,
        )
    win.refresh()


def _draw_preview(win, state, entry, spec, repo_root, platform, x, y, w, h) -> None:
    lines = preview_lines(entry, spec, repo_root, platform)
    wrapped: list[tuple[str, str]] = []
    for text, role in lines:
        wrapped.extend((chunk, role) for chunk in (word_wrap(text, w) if text else [""]))
    max_scroll = max(0, len(wrapped) - h)
    state.preview_scroll = min(state.preview_scroll, max_scroll)
    for slot in range(h):
        i = state.preview_scroll + slot
        if i >= len(wrapped):
            break
        text, role = wrapped[i]
        _add(win, y + slot, x, text, _attr(role), w)


def _draw_output(win, state, x, y, w, h) -> None:
    frame = SPINNER_FRAMES if cli_ui.can_encode(SPINNER_FRAMES[0]) else ASCII_SPINNER_FRAMES
    tick = int(time.monotonic() * 10) % len(frame)
    title = state.output_title or "output"
    if state.running:
        _add(win, y, x, f"{frame[tick]} {title} — running  Ctrl-C stop", _attr("warn"), w)
        body_y = y + 1
    else:
        role = "ok" if state.output_code == 0 else "fail"
        _add(win, y, x, f"{title} — exit {state.output_code}", _attr(role), w)
        body_y = y + 1
    body_h = max(1, h - 1)
    wrapped: list[str] = []
    for line in state.output:
        wrapped.extend(wrap_hard(line, w) or [""])
    if state.output_follow:
        state.output_scroll = max(0, len(wrapped) - body_h)
    max_scroll = max(0, len(wrapped) - body_h)
    state.output_scroll = min(state.output_scroll, max_scroll)
    for slot in range(body_h):
        i = state.output_scroll + slot
        if i >= len(wrapped):
            break
        _add(win, body_y + slot, x, wrapped[i], 0, w)


def _key_name(key: int) -> str:
    if not _CURSES_AVAILABLE:
        return ""
    mapping = {
        curses.KEY_UP: "UP",
        curses.KEY_DOWN: "DOWN",
        curses.KEY_LEFT: "LEFT",
        curses.KEY_RIGHT: "RIGHT",
        curses.KEY_PPAGE: "PGUP",
        curses.KEY_NPAGE: "PGDN",
        curses.KEY_HOME: "HOME",
        curses.KEY_END: "END",
        curses.KEY_BACKSPACE: "BACKSPACE",
        curses.KEY_RESIZE: "RESIZE",
    }
    if key in mapping:
        return mapping[key]
    if key == 27:
        return "ESC"
    if key == 3:
        return "CTRL_C"
    if key in {10, 13}:
        return "ENTER"
    if key == 9:
        return "TAB"
    if key in {8, 127}:
        return "BACKSPACE"
    if 32 <= key < 127:
        return chr(key)
    return ""


def _run_captured(win, state: AppState, argv: list[str], name: str, ctx: _Ctx) -> str:
    state.output = []
    state.output_title = f"oooconf {name}"
    state.output_code = None
    state.output_follow = True
    state.output_scroll = 0
    state.running = True
    state.focus = "output"
    state.status = ""
    lines_q: queue.Queue[str] = queue.Queue()
    env = {**os.environ, "OOOCONF_TUI_INNER": "1"}
    proc = subprocess.Popen(
        argv,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )

    def drain() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            lines_q.put(line.rstrip("\n"))

    threading.Thread(target=drain, daemon=True).start()
    win.timeout(100)
    result = "none"
    while True:
        while not lines_q.empty():
            state.output.append(strip_ansi(lines_q.get_nowait()))
        done = proc.poll() is not None
        if done:
            while not lines_q.empty():
                state.output.append(strip_ansi(lines_q.get_nowait()))
            state.output_code = proc.returncode
            state.running = False
            break
        draw(win, state, ctx.spec, ctx.repo_root, ctx.platform)
        try:
            raw = _tui._read_key(win)
        except Exception:
            raw = -1
        if raw == -1:
            continue
        if _key_name(raw) == "CTRL_C" or raw == ord("q"):
            proc.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired):
                state.output_code = proc.wait(timeout=5)
            if state.output_code is None:
                proc.kill()
                state.output_code = proc.wait()
            state.running = False
            state.output.append(f"[stopped — exit {state.output_code}]")
            result = "none"
            break
    state.status = f"{name} finished (exit {state.output_code})"
    with contextlib.suppress(Exception):
        win.timeout(-1)
    return result


@dataclass
class _Ctx:
    spec: CliSpec
    repo_root: Path
    platform: str


def _curses_main(stdscr: Any, ctx: _Ctx, state: AppState) -> int:
    curses.noecho()
    curses.cbreak()
    with contextlib.suppress(Exception):
        curses.curs_set(0)
    stdscr.keypad(True)
    stdscr.timeout(100)
    _init_colors()
    draw(stdscr, state, ctx.spec, ctx.repo_root, ctx.platform)
    while True:
        try:
            raw = _tui._read_key(stdscr)
        except Exception:
            raw = -1
        if raw == -1:
            continue
        key = _key_name(raw)
        if not key:
            continue
        if key == "RESIZE":
            draw(stdscr, state, ctx.spec, ctx.repo_root, ctx.platform)
            continue
        rows, _cols = stdscr.getmaxyx()
        action = state.handle_key(key, page=max(1, (rows - 4) // 2))
        entry = state.current
        if entry is not None and action == "run_external":
            argv = build_command_argv(entry.name, ctx.repo_root, map_platform(ctx.platform))
            raise _ExternalRun(argv, entry.name)
        if action == "quit":
            return 0
        if entry is not None and action == "run_captured":
            argv = build_command_argv(entry.name, ctx.repo_root, map_platform(ctx.platform))
            _run_captured(stdscr, state, argv, entry.name, ctx)
        draw(stdscr, state, ctx.spec, ctx.repo_root, ctx.platform)


def map_platform(platform: str) -> str:
    if platform in {"windows", "unix"}:
        return platform
    return "windows" if sys.platform == "win32" else "unix"


def run_tui(spec: CliSpec, repo_root: Path, platform: str) -> int:
    entries = build_entries(spec)
    state = AppState(entries=entries)
    ctx = _Ctx(spec=spec, repo_root=repo_root, platform=platform)
    try:
        return curses.wrapper(lambda s: _curses_main(s, ctx, state))
    except _ExternalRun as external:
        print(f"▸ oooconf {external.name}  (in terminal — TUI closed)")
        env = {**os.environ, "OOOCONF_TUI_INNER": "1"}
        completed = subprocess.run(external.argv, env=env, check=False)
        return int(completed.returncode)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="oooconf interactive TUI dashboard.")
    parser.add_argument("--repo-root", default=str(SCRIPT_DIR.parents[1]))
    parser.add_argument("--platform", choices=["auto", "unix", "windows"], default="auto")
    parser.add_argument("--list", action="store_true", help="print entries as plain rows and exit")
    args = parser.parse_args(argv)
    repo_root = Path(args.repo_root)
    spec_path = repo_root / SPEC_REL_PATH
    if not spec_path.is_file():
        print(f"oooconf tui: spec not found at {spec_path}", file=sys.stderr)
        return 2
    spec = load_cli_spec(spec_path)
    if args.list:
        for entry in build_entries(spec):
            print(f"{entry.group}\t{entry.name}\t{entry.description}")
        return 0
    if os.environ.get("OOOCONF_TUI_INNER") == "1":
        print("oooconf tui: already inside the TUI — pick a command instead.", file=sys.stderr)
        return 2
    if not _CURSES_AVAILABLE or not _tui.is_interactive():
        print(
            "oooconf tui needs an interactive terminal.\n"
            "Try:  oooconf --help   ·   oooconf doctor   ·   oooconf tui --list",
            file=sys.stderr,
        )
        return 2
    try:
        return run_tui(spec, repo_root, args.platform)
    except Exception:
        print(
            "oooconf tui: could not open the terminal UI here.\nTry:  oooconf --help   ·   oooconf doctor",
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
