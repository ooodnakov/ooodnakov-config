#!/usr/bin/env python3
"""oooconf TUI dashboard: every command in one keyboard-driven screen.

Layout (Operate mode — scan, filter, act, watch output)::

    oooconf ── control center                    catppuccin · windows  12:03
    COMMANDS                │  <icon> oooconf doctor
    SETUP                   │  Run structured health checks
      bootstrap ·unix       │  [linux macos windows]  oooconf.doctor
      install               │  ─────────────────────
    INSPECT & VALIDATE      │  Usage: oooconf doctor ...
      ▸ doctor              │
    ↑↓ navigate · / filter · ⏎ open/run · e terminal · ? help · q quit

The list is the real command tree: containers (agents, secrets, snapshot,
shell, wm, fleet) open into their subcommands with Enter/→; ←/h goes back.
Read-only leaves run captured into the preview pane with a live spinner;
everything mutating or prompting asks first, then runs in the real terminal
(curses suspends, the command inherits the tty, then the TUI resumes after
Enter). Non-interactive use is untouched: without a tty, `--list` prints
plain rows and a bare launch prints a hint — pipes and `--format json` stay
byte-stable.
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
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import cli_ui  # noqa: E402
import tui as _tui  # noqa: E402
from oooconf_cli_spec import CliSpec, Command, load_cli_spec  # noqa: E402
from render_help import MAIN_GROUPS, _render_spec_fallback, render_command  # noqa: E402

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

# Read-only command paths whose output is safe to capture into the pane.
CAPTURED_SAFE: frozenset[tuple[str, ...]] = frozenset(
    {
        ("doctor",),
        ("status",),
        ("plan",),
        ("dry-run",),
        ("version",),
        ("snapshot", "inspect"),
        ("agents", "detect"),
        ("agents", "doctor"),
        ("agents", "status"),
        ("agents", "mcp", "status"),
        ("secrets", "doctor"),
        ("secrets", "list"),
        ("secrets", "ls"),
        ("secrets", "status"),
        ("shell", "status"),
        ("wm", "status"),
        ("wm", "bar", "status"),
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
    """One node in the oooconf command tree (path is the full command path)."""

    path: tuple[str, ...]
    description: str
    handler_id: str
    platforms: tuple[str, ...]
    group: str
    children: tuple[Entry, ...] = ()

    @property
    def name(self) -> str:
        return self.path[-1]

    @property
    def full_name(self) -> str:
        return " ".join(self.path)

    @property
    def has_children(self) -> bool:
        return bool(self.children)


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


def find_command_node(spec: CliSpec, path: Sequence[str]) -> Command | None:
    """Resolve a full command path in the spec tree (None if unknown)."""
    if not path:
        return None
    node = spec.commands.get(path[0])
    for segment in path[1:]:
        if node is None:
            return None
        node = node.subcommands.get(segment)
    return node


def _build_entry(path: tuple[str, ...], cmd: Command, group: str) -> Entry:
    children = tuple(
        _build_entry((*path, sub_name), sub_cmd, group)
        for sub_name, sub_cmd in cmd.subcommands.items()
        if sub_cmd.alias_for is None
    )
    return Entry(
        path=path,
        description=cmd.description,
        handler_id=cmd.handler_id,
        platforms=cmd.platforms,
        group=group,
        children=children,
    )


def build_entries(spec: CliSpec) -> list[Entry]:
    """Command tree roots in MAIN_GROUPS order, leftovers under Other."""
    group_of: dict[str, str] = {}
    for _icon, title, names in MAIN_GROUPS:
        for name in names:
            group_of.setdefault(name, title)
    entries: list[Entry] = []
    for name, cmd in spec.commands.items():
        if cmd.alias_for is not None or name in {"help"}:
            continue
        entries.append(_build_entry((name,), cmd, group_of.get(name, "Other")))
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


def build_command_argv(command: str | Sequence[str], repo_root: Path, platform: str) -> list[str]:
    parts = [command] if isinstance(command, str) else list(command)
    if platform == "windows":
        return [
            "pwsh",
            "-NoProfile",
            "-File",
            str(repo_root / "scripts/setup/ooodnakov.ps1"),
            *parts,
        ]
    return ["bash", str(repo_root / "scripts/setup/ooodnakov.sh"), *parts]


def strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


@dataclass
class AppState:
    entries: list[Entry]
    platforms: tuple[str, ...] = field(default_factory=current_platforms)
    scope: tuple[str, ...] = ()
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
    def scope_entry(self) -> Entry | None:
        if not self.scope:
            return None
        nodes: Sequence[Entry] = self.entries
        node: Entry | None = None
        for segment in self.scope:
            node = next((e for e in nodes if e.name == segment), None)
            if node is None:
                return None
            nodes = node.children
        return node

    @property
    def visible_entries(self) -> list[Entry]:
        node = self.scope_entry
        return list(node.children) if node is not None else list(self.entries)

    @property
    def filtered(self) -> list[Entry]:
        return filter_entries(self.visible_entries, self.query)

    @property
    def current(self) -> Entry | None:
        items = self.filtered
        if not items:
            return None
        return items[min(self.cursor, len(items) - 1)]

    def _clamp_cursor(self) -> None:
        items = self.filtered
        self.cursor = max(0, min(self.cursor, len(items) - 1)) if items else 0

    def enter_scope(self, entry: Entry) -> None:
        self.scope = entry.path
        self.cursor = 0
        self.query = ""
        self.filtering = False
        self.preview_scroll = 0
        self.list_offset = 0
        self.status = ""

    def go_up(self) -> bool:
        if not self.scope:
            return False
        left_name = self.scope[-1]
        self.scope = self.scope[:-1]
        self.query = ""
        self.filtering = False
        self.preview_scroll = 0
        self.list_offset = 0
        names = [e.name for e in self.visible_entries]
        self.cursor = names.index(left_name) if left_name in names else 0
        return True

    def _decide_run(self, entry: Entry, external: bool) -> str:
        if not entry_applicable(entry, self.platforms):
            self.status = f"{entry.full_name} is not available on this platform"
            return "none"
        if entry.path == ("tui",):
            self.status = "already in the TUI"
            return "none"
        if entry.path in CAPTURED_SAFE:
            return "run_external" if external else "run_captured"
        self.pending = entry
        self.pending_action = "run_external"
        return "confirm"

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
                self.status = f"cancelled: {self.pending.full_name}"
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
        elif key in {"RIGHT", "l"} and self.focus == "list":
            entry = self.current
            if entry is not None and entry.has_children:
                self.enter_scope(entry)
                return "none"
        elif key in {"LEFT", "h"} and self.focus == "list":
            if self.go_up():
                return "none"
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
                if entry.has_children:
                    self.enter_scope(entry)
                    return "none"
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
            elif self.scope:
                self.go_up()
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


def _entry_platforms(platform: str) -> tuple[str, ...]:
    if platform == "auto":
        return current_platforms()
    if platform == "windows":
        return ("windows",)
    return ("linux", "macos")


def preview_lines(entry: Entry, spec: CliSpec, repo_root: Path, platform: str) -> list[tuple[str, str]]:
    """(text, role) lines for the preview pane: identity, badges, help body."""
    lines: list[tuple[str, str]] = [
        (f"{cli_ui.cmd_icon(entry.path[0])}  oooconf {entry.full_name}", "title"),
        (entry.description, "desc"),
        (
            f"[{' '.join(entry.platforms)}]   {entry.handler_id}   · {entry.group}",
            "badge",
        ),
        ("", "blank"),
    ]
    if not entry_applicable(entry, _entry_platforms(platform)):
        lines.append(
            (f"{_icon_prefix('warn')}Not available on this platform ({'/'.join(entry.platforms)} only).", "warn")
        )
        lines.append(("", "blank"))
    elif entry.has_children:
        child_names = " ".join(child.name for child in entry.children)
        lines.append((f"{_icon_prefix('folder')}{len(entry.children)} subcommands: {child_names}", "info"))
        lines.append(
            (
                f"{_icon_prefix('enter')}Enter opens subcommands · {_icon_prefix('terminal')}e runs this command in the terminal",
                "hint",
            )
        )
        lines.append(("", "blank"))
    elif entry.path in CAPTURED_SAFE:
        lines.append(
            (
                f"{_icon_prefix('enter')}Enter runs here and shows output · {_icon_prefix('terminal')}e runs in the terminal",
                "hint",
            )
        )
        lines.append(("", "blank"))
    else:
        lines.append((f"{_icon_prefix('enter')}Enter asks to confirm, then runs in the terminal", "hint"))
        lines.append(("", "blank"))

    body = ""
    if len(entry.path) == 1:
        body = render_command(spec, entry.name, repo_root, platform=platform) or ""
    if not body:
        node = find_command_node(spec, entry.path)
        if node is not None:
            fallback = _render_spec_fallback(entry.full_name, node)
            body = f"== oooconf {entry.full_name}\n{'-' * (len(entry.full_name) + 11)}\n{fallback}\n"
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

_TUI_GLYPHS_NERD = {
    "pointer": "\uf105",
    "chevron_down": "\uf107",
    "arrow_left": "\uf060",
    "arrow_right": "\uf061",
    "arrow_up": "\uf062",
    "arrow_down": "\uf063",
    "folder": "\uf07b",
    "file": "\uf15b",
    "check": "\uf00c",
    "warn": "\uf071",
    "fail": "\uf057",
    "info": "\uf05a",
    "dot": "\uf111",
    "keyboard": "\uf11c",
    "help": "\uf059",
    "search": "\uf002",
    "terminal": "\uf120",
    "clock": "\uf017",
    "theme": "\uf1fc",
    "enter": "\uf149",
    "pane": "\uf0db",
    "power": "\uf011",
    "linux": "\uf17c",
    "apple": "\uf179",
    "windows": "\uf17a",
}
_TUI_GLYPHS_ASCII = {
    "pointer": ">",
    "chevron_down": "v",
    "arrow_left": "<-",
    "arrow_right": "->",
    "arrow_up": "^",
    "arrow_down": "v",
    "folder": "[+]",
    "file": "[.]",
    "check": "[ok]",
    "warn": "[!]",
    "fail": "[x]",
    "info": "[i]",
    "dot": "*",
    "keyboard": "keys",
    "help": "?",
    "search": "/",
    "terminal": "term",
    "clock": "clk",
    "theme": "theme",
    "enter": "Enter",
    "pane": "pane",
    "power": "q",
    "linux": "linux",
    "apple": "macos",
    "windows": "win",
}


def _nerd_enabled() -> bool:
    return cli_ui.supports_nerd_font_output() and cli_ui.can_encode("\uf105")


def _glyph(name: str) -> str:
    table = _TUI_GLYPHS_NERD if _nerd_enabled() else _TUI_GLYPHS_ASCII
    return table.get(name, "")


def _icon_prefix(name: str) -> str:
    """Nerd-mode icon prefix; empty in ASCII fallback so text stays clean."""
    if not _nerd_enabled():
        return ""
    glyph = _glyph(name)
    return f"{glyph} " if glyph else ""


def _frame_chars() -> dict[str, str]:
    if _nerd_enabled():
        return {"tl": "╭", "tr": "╮", "bl": "╰", "br": "╯", "h": "─", "v": "│"}
    return {"tl": "+", "tr": "+", "bl": "+", "br": "+", "h": "-", "v": "|"}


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


def _draw_panel(win: Any, rect: Rect, title: str, right_label: str = "", role: str = "muted") -> Rect:
    if rect.h < 3 or rect.w < 8:
        return rect
    for y in range(rect.y, rect.y + rect.h):
        _add(win, y, rect.x, " " * rect.w, 0, rect.w)
    chars = _frame_chars()
    inner_w = max(0, rect.w - 2)
    left_piece = truncate(f" {title} ", inner_w) if title else ""
    if right_label:
        right_piece = f" {right_label} "
        if display_width(left_piece) + display_width(right_piece) <= inner_w:
            gap = inner_w - display_width(left_piece) - display_width(right_piece)
            middle = left_piece + chars["h"] * gap + right_piece
        else:
            middle = left_piece + chars["h"] * max(0, inner_w - display_width(left_piece))
    else:
        middle = left_piece + chars["h"] * max(0, inner_w - display_width(left_piece))
    _add(win, rect.y, rect.x, chars["tl"] + middle + chars["tr"], _attr(role), rect.w)
    for y in range(rect.y + 1, rect.y + rect.h - 1):
        _add(win, y, rect.x, chars["v"], _attr("muted"))
        _add(win, y, rect.x + rect.w - 1, chars["v"], _attr("muted"))
    _add(win, rect.y + rect.h - 1, rect.x, chars["bl"] + chars["h"] * inner_w + chars["br"], _attr("muted"), rect.w)
    return Rect(rect.x + 2, rect.y + 1, max(1, rect.w - 4), max(1, rect.h - 2))


def _sidebar_rows(state: AppState) -> list[tuple[str, Entry | str, int]]:
    """(kind, payload, entry_index) — group headers carry no cursor stop."""
    rows: list[tuple[str, Entry | str, int]] = []
    last_group = ""
    show_groups = not state.scope and not state.query
    for idx, entry in enumerate(state.filtered):
        if show_groups and entry.group != last_group:
            rows.append(("group", entry.group.upper(), -1))
            last_group = entry.group
        rows.append(("entry", entry, idx))
    return rows


def _draw_modal(
    win: Any,
    cols: int,
    rows: int,
    lines: list[tuple[str, str]],
    width: int,
    *,
    title_icon: str = "",
) -> None:
    height = len(lines) + 2
    w = min(width, max(10, cols - 4))
    h = min(height, max(3, rows - 2))
    x = max(0, (cols - w) // 2)
    y = max(0, (rows - h) // 2)
    chars = _frame_chars()
    tl, tr, bl, br = chars["tl"], chars["tr"], chars["bl"], chars["br"]
    horiz, vert = chars["h"], chars["v"]
    for i in range(1, h - 1):
        _add(win, y + i, x, " " * w, 0, w)
    _add(win, y, x, tl + horiz * max(0, w - 2) + tr, _attr("section"), w)
    for i in range(1, h - 1):
        _add(win, y + i, x, vert, _attr("muted"))
        _add(win, y + i, x + w - 1, vert, _attr("muted"))
    _add(win, y + h - 1, x, bl + horiz * max(0, w - 2) + br, _attr("section"), w)
    for i, (text, role) in enumerate(lines[: h - 2]):
        if i == 0 and title_icon:
            text = f"{title_icon} {text}"
        _add(win, y + 1 + i, x + 2, text, _attr(role), w - 4)


HELP_LINES: tuple[tuple[str, str], ...] = (
    ("Keys", "title"),
    ("  ↑ ↓ / j k    move · PgUp PgDn · g G top/bottom", "plain"),
    ("  Enter / →    open subcommands, or run a leaf command", "plain"),
    ("  ← / h        back to the parent command list", "plain"),
    ("  /            fuzzy filter (type, Enter done, Esc clear)", "plain"),
    ("  Tab          focus preview / output pane", "plain"),
    ("  e            run the selected command in the terminal", "plain"),
    ("  ?            this help · q quit · Ctrl-C stop a run", "plain"),
    ("", "blank"),
    ("Read-only leaves run here with live output; mutating ones ask first.", "muted"),
    ("Theme: OOOCONF_THEME · Icons: OOOCONF_ASCII=1 · No color: NO_COLOR", "muted"),
)


def _footer_hint(state: AppState) -> tuple[str, str]:
    """Context-sensitive key hint and its color role."""
    g = _TUI_GLYPHS_NERD if _nerd_enabled() else _TUI_GLYPHS_ASCII
    if state.filtering:
        return (
            f" {g['search']} filter: /{state.query}▌   {g['enter']} done · {g['arrow_left']} clear · "
            f"{g['arrow_up']}{g['arrow_down']} move ",
            "muted",
        )
    if state.running:
        return f" {_icon_prefix('terminal')}running… · Ctrl-C stop ", "warn"
    if state._in_output():
        return f" {g['arrow_left']} back to list · {g['arrow_up']}{g['arrow_down']} scroll ", "muted"
    if state.status:
        return f" {_icon_prefix('info')}{state.status} ", "warn"
    entry = state.current
    parts: list[str] = []
    if state.scope:
        parts.append(f"{g['arrow_left']} back")
    parts.append(f"{g['arrow_up']}{g['arrow_down']} navigate")
    parts.append(f"{g['search']} filter")
    if entry is not None and entry.has_children:
        parts.append(f"{g['enter']} open subcommands")
    elif entry is not None and entry.path in CAPTURED_SAFE:
        parts.append(f"{g['enter']} run here")
    elif entry is not None:
        parts.append(f"{g['enter']} run in terminal")
    parts.append(f"{_icon_prefix('terminal')}terminal")
    parts.append(f"{_icon_prefix('pane')}pane")
    parts.append(f"{g['help']} help")
    parts.append(f"{g['power']} quit")
    return " " + " · ".join(parts) + " ", "muted"


def draw(win: Any, state: AppState, spec: CliSpec, repo_root: Path, platform: str) -> None:
    rows, cols = win.getmaxyx()
    if rows < 3 or cols < 10:
        return
    header, sidebar, preview, footer = compute_layout(cols, rows)
    theme_key = os.environ.get("OOOCONF_THEME", "default").lower()
    theme = theme_key if theme_key in cli_ui.THEME_COLORS else "default"
    now = time.strftime("%H:%M")
    plat = state.platforms[0]
    left = f" {_icon_prefix('terminal')}oooconf — control center"
    plat_key = "apple" if plat == "macos" else plat
    right = f"{_icon_prefix('theme')}{theme} · {_icon_prefix(plat_key)}{plat} {_icon_prefix('clock')}{now} "
    title_w = min(display_width(left), cols)
    avail = cols - title_w
    win.erase()
    _add(win, header.y, 0, left, _attr("section"), title_w)
    if avail >= 4:
        right_w = min(display_width(right), avail - 1)
        _add(win, header.y, cols - right_w, right, _attr("muted"), right_w)

    # Side-by-side leaves one blank gap column before the preview panel.
    if preview.x > sidebar.x + sidebar.w - 1 and cols >= 64:
        side_rect = Rect(sidebar.x, sidebar.y, max(8, sidebar.w - 1), sidebar.h)
        preview_rect = preview
    else:
        side_rect = sidebar
        preview_rect = preview

    # Sidebar
    shown = state.filtered
    crumb = f" {_glyph('pointer')} ".join(("oooconf", *state.scope)) if state.scope else "COMMANDS"
    count = f"{len(shown)}/{len(state.visible_entries)}"
    inner = _draw_panel(win, side_rect, crumb, count)
    row_y = inner.y
    if state.query or state.filtering:
        prompt = f"/{state.query}" + ("▌" if state.filtering else "")
        _add(win, row_y, inner.x, prompt, _attr("info"), inner.w)
        row_y += 1
    body_rows = _sidebar_rows(state)
    visible_h = max(1, inner.y + inner.h - row_y)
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
            _add(win, y, inner.x, f"{cli_ui.icon('section')} {payload}", _attr("group"), inner.w)
            continue
        assert isinstance(payload, Entry)
        entry = payload
        selected = idx == state.cursor and state.focus == "list"
        dim = not entry_applicable(entry, state.platforms)
        marker = f"{_glyph('pointer')} " if idx == state.cursor else "  "
        if len(entry.path) == 1:
            icon = cli_ui.cmd_icon(entry.path[0])
        else:
            icon = _glyph("folder") if entry.has_children else _glyph("file")
        suffix = ""
        if entry.has_children:
            suffix += f" {_glyph('pointer')}{len(entry.children)}"
        if dim:
            suffix += f" ·{entry.platforms[0]}"
        text = f"{marker}{icon} {entry.name}{suffix}"
        if selected:
            _add(win, y, inner.x, _pad(" " + text, inner.w), _attr("selected"), inner.w)
        else:
            _add(win, y, inner.x + 1, text, _attr("muted" if dim else "plain"), inner.w - 1)
    if not shown:
        _add(win, row_y, inner.x + 1, "no match — Esc clears filter", _attr("warn"), inner.w - 1)

    # Preview / output
    output_active = state._in_output() and (state.output or state.running)
    if output_active:
        panel_title = "Output"
        if state.running:
            panel_right = "running"
        elif state.output_code is not None:
            panel_right = f"exit {state.output_code}"
        else:
            panel_right = ""
    else:
        panel_title = "Preview"
        panel_right = ""
    pane_inner = _draw_panel(win, preview_rect, panel_title, panel_right)
    if output_active:
        _draw_output(win, state, pane_inner.x, pane_inner.y, pane_inner.w, pane_inner.h)
    else:
        current = state.current
        if current is not None:
            _draw_preview(
                win,
                state,
                current,
                spec,
                repo_root,
                platform,
                pane_inner.x,
                pane_inner.y,
                pane_inner.w,
                pane_inner.h,
            )

    # Footer
    hint, hint_role = _footer_hint(state)
    _add(win, footer.y, 0, _pad(hint, cols), _attr(hint_role), cols)

    if state.show_help:
        _draw_modal(win, cols, rows, list(HELP_LINES), 72, title_icon=_icon_prefix("keyboard").strip())
    if state.pending is not None:
        _draw_modal(
            win,
            cols,
            rows,
            [
                (f"Run oooconf {state.pending.full_name}?", "title"),
                ("", "blank"),
                ("This may change files or state and runs in", "plain"),
                ("your terminal, with its own prompts.", "plain"),
                ("", "blank"),
                ("  y / Enter   run      n / Esc   cancel", "warn"),
            ],
            58,
            title_icon=_icon_prefix("warn").strip(),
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
    frame = SPINNER_FRAMES if _nerd_enabled() else ASCII_SPINNER_FRAMES
    tick = int(time.monotonic() * 10) % len(frame)
    title = state.output_title or "output"
    if state.running:
        _add(win, y, x, f"{frame[tick]} {title} — running  Ctrl-C stop", _attr("warn"), w)
        body_y = y + 1
    else:
        role = "ok" if state.output_code == 0 else "fail"
        status_prefix = _icon_prefix("check" if state.output_code == 0 else "fail")
        _add(win, y, x, f"{status_prefix}{title} — exit {state.output_code}", _attr(role), w)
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


def _iter_entries(entries: Sequence[Entry]) -> list[Entry]:
    flat: list[Entry] = []
    for entry in entries:
        flat.append(entry)
        flat.extend(_iter_entries(entry.children))
    return flat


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
            argv = build_command_argv(entry.path, ctx.repo_root, map_platform(ctx.platform))
            raise _ExternalRun(argv, entry.full_name)
        if action == "quit":
            return 0
        if entry is not None and action == "run_captured":
            argv = build_command_argv(entry.path, ctx.repo_root, map_platform(ctx.platform))
            _run_captured(stdscr, state, argv, entry.full_name, ctx)
        draw(stdscr, state, ctx.spec, ctx.repo_root, ctx.platform)


def map_platform(platform: str) -> str:
    if platform in {"windows", "unix"}:
        return platform
    return "windows" if sys.platform == "win32" else "unix"


def run_tui(spec: CliSpec, repo_root: Path, platform: str) -> int:
    entries = build_entries(spec)
    state = AppState(entries=entries)
    ctx = _Ctx(spec=spec, repo_root=repo_root, platform=platform)
    while True:
        try:
            return curses.wrapper(lambda s: _curses_main(s, ctx, state))
        except _ExternalRun as external:
            print(f"\n▸ oooconf {external.name}  (in your terminal)\n")
            env = {**os.environ, "OOOCONF_TUI_INNER": "1"}
            completed = subprocess.run(external.argv, env=env, check=False)
            state.status = f"oooconf {external.name} finished (exit {completed.returncode})"
            if not sys.stdin.isatty():
                return int(completed.returncode)
            try:
                input("\nPress Enter to return to the TUI (Ctrl-C to exit)… ")
            except (EOFError, KeyboardInterrupt):
                print()
                return int(completed.returncode)
            state.output.clear()
            state.output_code = None
            state.focus = "list"
            continue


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
        for entry in _iter_entries(build_entries(spec)):
            print(f"{entry.group}\t{entry.full_name}\t{entry.description}")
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
