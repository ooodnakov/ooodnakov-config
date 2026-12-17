#!/usr/bin/env python3
"""oooconf TUI dashboard: every command in one keyboard-driven screen.

Layout (Operate mode — scan, filter, act, watch output)::

    oooconf — control center                     catppuccin · windows  12:03
    ╭ COMMANDS ─────────── 22/22 ╮ ╭ Preview ──────────────────────── 1-18/40 ╮
    │  SETUP                     │ │  <icon>  oooconf doctor                  │
    │    bootstrap ·unix         │ │  Run structured health checks            │
    │    install                 │ │  [linux macos windows] · read-only       │
    │  INSPECT & VALIDATE        │ │  ────────────────────────────────────    │
    │    ▸ doctor                │ │  Usage: oooconf doctor ...               │
    ╰────────────────────────────╯ ╰──────────────────────────────────────────╯
    ↑↓ navigate · / filter · ⏎ run here · a args · e terminal · t theme · ? help · q quit

The list is the real command tree: containers (agents, secrets, snapshot,
shell, wm, fleet) open into their subcommands with Enter/→; ←/h/Backspace goes
back. Fuzzy filtering (`/`) searches both the current level and nested
subcommands below it. Read-only leaves run captured into the preview pane with
a live spinner and colorized output; `a` opens an inline arguments prompt with
Tab completion from the CLI spec; everything mutating or prompting asks first,
then runs in the real terminal (curses suspends, the command inherits the tty,
then the TUI resumes after Enter). `t` cycles themes live. Non-interactive use
is untouched: without a tty, `--list` prints plain rows and a bare launch prints
a hint — pipes and `--format json` stay byte-stable.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import queue
import re
import shlex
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
_HINT_LINE_RE = re.compile(r"^\s+(?:oooconf\b|OOODNAKOV_|OOOCONF_|\$env:OOOCONF_|\./scripts/|eval\s+\"\$\(oooconf\b)")
_RULE_LINE_RE = re.compile(r"^\s*[-─=]{3,}\s*$")
_SECTION_BANNER_RE = re.compile(r"^(?:==|\uf054)\s+oooconf\b")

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
        ("agents", "skills", "view"),
        ("secrets", "doctor"),
        ("secrets", "list"),
        ("secrets", "ls"),
        ("secrets", "status"),
        ("shell", "status"),
        ("color", "status"),
        ("color", "list"),
        ("delta", "status"),
        ("wm", "status"),
        ("wm", "bar", "status"),
        ("wm", "bar", "zebar-config", "status"),
        ("wm", "bar", "zebar-config", "list"),
        ("wm", "komorebi", "status"),
        ("komorebi", "status"),
    }
)
# Commands that require arguments/flags to succeed; Enter opens the args modal
# with a smart prefill (optional) and placeholder syntax hint.
_REQUIRED_ARGS_PROMPTS: dict[tuple[str, ...], tuple[str, str]] = {
    ("rollback",): ("--last", "--last (roll back the latest eligible transaction)"),
    ("snapshot", "inspect"): ("", "<snapshot.toml> [--format text|json]"),
    ("snapshot", "apply"): ("", "<snapshot.toml>"),
    ("secrets", "add"): ("", "<KEY> <VALUE or bw://item/...>"),
    ("secrets", "remove"): ("", "<KEY>"),
    ("secrets", "rm"): ("", "<KEY>"),
    ("secrets", "del"): ("", "<KEY>"),
    ("agents", "mcp", "add"): ("--name ", "--name <server> --json '<json>' [--preview] [--sync-now]"),
    ("agents", "provider", "sync"): ("minimax --check", "<provider> [--check] [--dry-run] [--region global|china]"),
    ("agents", "skills", "add"): ("", "<source> [--sync-now] [--check]"),
    ("fleet", "sync"): ("--all --dry-run", "[HOST...] [--all] [--dry-run] [--resolve] [--jobs N]"),
    ("wm", "bar", "zebar-config", "set"): ("", "<config-name>"),
}
# Documented subcommand branches dispatched by ooodnakov.sh/.ps1 whose nested leaves
# are not expanded as [subcommands] in oooconf-cli-spec.toml.
_EXTRA_SUBCOMMANDS: dict[tuple[str, ...], tuple[tuple[str, str, tuple[tuple[str, str], ...]], ...]] = {
    ("komorebi",): (
        ("status", "show whether komorebi is running", ()),
        ("start", "start komorebi", ()),
        ("stop", "stop komorebi", ()),
        ("reload", "restart komorebi when running", ()),
    ),
    ("wm", "komorebi"): (
        ("status", "show whether komorebi is running", ()),
        ("start", "start komorebi (pass --bar to include bar)", ()),
        ("stop", "stop komorebi (pass --bar to include bar)", ()),
        ("reload", "restart komorebi when running", ()),
    ),
    ("wm", "bar"): (
        (
            "zebar-config",
            "manage zebar bar configurations (status, list, set)",
            (
                ("status", "show active zebar configuration"),
                ("list", "list available zebar configurations"),
                ("set", "set active zebar configuration"),
            ),
        ),
    ),
}
# Mutating commands that become read-only when invoked with --dry-run or --check.
_DRY_RUN_CAPTURED_PATHS: frozenset[tuple[str, ...]] = frozenset(
    {
        ("install",),
        ("deps",),
        ("update",),
        ("delete",),
        ("remove",),
        ("lock",),
        ("update-pins",),
        ("completions",),
        ("link",),
        ("minimal",),
        ("agents", "sync"),
        ("agents", "update"),
        ("agents", "install"),
        ("agents", "mcp", "sync"),
        ("agents", "rtk", "init"),
        ("agents", "provider", "sync"),
        ("agents", "skills", "sync"),
        ("secrets", "sync"),
        ("fleet", "sync"),
    }
)
THEME_NAMES: tuple[str, ...] = tuple(cli_ui.THEME_COLORS)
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
    options: tuple[str, ...] = ()
    values: tuple[str, ...] = ()
    is_value: bool = False

    @property
    def name(self) -> str:
        return self.path[-1]

    @property
    def full_name(self) -> str:
        return " ".join(self.path)

    @property
    def has_children(self) -> bool:
        return bool(self.children)

    @property
    def arg_suggestions(self) -> tuple[str, ...]:
        """Candidate subcommands, values, and option flags for inline Tab completion."""
        seen: set[str] = set()
        ordered: list[str] = []
        child_names = tuple(child.name for child in self.children)
        for token in (*child_names, *self.values, *self.options):
            if token not in seen:
                seen.add(token)
                ordered.append(token)
        return tuple(ordered)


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


def is_captured_safe(path: tuple[str, ...], extra_args: Sequence[str] = ()) -> bool:
    """Whether running `oooconf <path> <extra_args>` is read-only and non-interactive."""
    args = tuple(extra_args)
    if "--select" in args:
        return False
    if any(flag in {"-h", "--help"} for flag in args):
        return True
    if path in CAPTURED_SAFE:
        return True
    if path == ("color",) and args in {("status",), ("list",)}:
        return True
    if path == ("delta",) and args == ("status",):
        return True
    if len(path) == 2 and path[0] == "shell" and args == ("status",):
        return True
    if len(path) == 3 and path[0] == "shell" and path[2] == "status":
        return True
    if path[:2] == ("agents", "install") and any(flag in {"--dry-run", "-n", "--check"} for flag in args):
        return True
    return path in _DRY_RUN_CAPTURED_PATHS and any(flag in {"--dry-run", "-n", "--check"} for flag in args)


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
    child_list: list[Entry] = [
        _build_entry((*path, sub_name), sub_cmd, group)
        for sub_name, sub_cmd in cmd.subcommands.items()
        if sub_cmd.alias_for is None
    ]
    existing_names = {child.name for child in child_list}
    if path in _EXTRA_SUBCOMMANDS:
        for extra_name, extra_desc, nested in _EXTRA_SUBCOMMANDS[path]:
            if extra_name in existing_names:
                continue
            nested_children = tuple(
                Entry(
                    path=(*path, extra_name, sub_name),
                    description=sub_desc,
                    handler_id=f"{cmd.handler_id}.{extra_name}.{sub_name}",
                    platforms=cmd.platforms,
                    group=group,
                )
                for sub_name, sub_desc in nested
            )
            child_list.append(
                Entry(
                    path=(*path, extra_name),
                    description=extra_desc,
                    handler_id=f"{cmd.handler_id}.{extra_name}",
                    platforms=cmd.platforms,
                    group=group,
                    children=nested_children,
                    options=("--bar",) if path == ("wm", "komorebi") and extra_name in {"start", "stop"} else (),
                )
            )
            existing_names.add(extra_name)
    if not child_list and cmd.values:
        parent_opts = tuple(cmd.options.keys())
        for val_name, val_desc in cmd.values.items():
            child_list.append(
                Entry(
                    path=(*path, val_name),
                    description=val_desc,
                    handler_id=f"{cmd.handler_id}.{val_name}",
                    platforms=cmd.platforms,
                    group=group,
                    options=parent_opts,
                    is_value=True,
                )
            )
    return Entry(
        path=path,
        description=cmd.description,
        handler_id=cmd.handler_id,
        platforms=cmd.platforms,
        group=group,
        children=tuple(child_list),
        options=tuple(cmd.options.keys()),
        values=tuple(cmd.values.keys()),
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
    candidates: list[int] = []
    name_score = _subsequence_score(query, entry.name)
    if name_score is not None:
        candidates.append(name_score)
    if len(entry.path) > 1:
        full_score = _subsequence_score(query, entry.full_name)
        if full_score is not None:
            candidates.append(max(1, full_score - 5))
    desc = _subsequence_score(query, entry.description)
    if desc is not None:
        candidates.append(desc // 2)
    return max(candidates) if candidates else None


def filter_entries(entries: list[Entry], query: str) -> list[Entry]:
    if not query.strip():
        return list(entries)
    scored = [(fuzzy_score(query, e), len(e.path), i, e) for i, e in enumerate(entries)]
    kept = [(s, depth, i, e) for s, depth, i, e in scored if s is not None]
    kept.sort(key=lambda item: (-item[0], item[1], item[2]))
    return [e for _s, _depth, _i, e in kept]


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
    """Greedy word wrap preserving leading indent; aligned short lines stay intact."""
    if width <= 0:
        return []
    if not text.strip():
        return [""]
    if display_width(text) <= width:
        return [text]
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


def build_command_argv(
    command: str | Sequence[str],
    repo_root: Path,
    platform: str,
    extra_args: Sequence[str] = (),
) -> list[str]:
    parts = [command] if isinstance(command, str) else list(command)
    parts.extend(extra_args)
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


def _complete_arg_token(args_text: str, suggestions: Sequence[str]) -> str:
    """Tab-complete or cycle the trailing token in an argument string."""
    if not suggestions:
        return args_text
    if not args_text or args_text.endswith(" "):
        return f"{args_text}{suggestions[0]} "
    head, _, tail = args_text.rpartition(" ")
    prefix = f"{head} " if head else ""
    if tail in suggestions:
        next_idx = (suggestions.index(tail) + 1) % len(suggestions)
        return f"{prefix}{suggestions[next_idx]}"
    matches = [token for token in suggestions if token.startswith(tail)]
    if not matches:
        return args_text
    return f"{prefix}{matches[0]}"


def _format_duration(seconds: float) -> str:
    if seconds < 10:
        return f"{seconds:.1f}s"
    if seconds < 60:
        return f"{int(seconds)}s"
    mins, secs = divmod(int(seconds), 60)
    return f"{mins}m{secs:02d}s"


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
    output_started: float = 0.0
    output_elapsed: float | None = None
    running: bool = False
    pending: Entry | None = None
    pending_action: str = ""
    pending_args: tuple[str, ...] = ()
    run_entry: Entry | None = None
    run_args: tuple[str, ...] = ()
    last_run_path: tuple[str, ...] = ()
    last_run_args: tuple[str, ...] = ()
    last_run_name: str = ""
    editing_args: bool = False
    args_text: str = ""
    args_entry: Entry | None = None
    args_error: str = ""
    args_hint: str = ""
    args_required: bool = False
    theme: str | None = None
    show_help: bool = False
    status: str = ""
    list_offset: int = 0

    def active_theme(self) -> str:
        candidate = self.theme if self.theme is not None else os.environ.get("OOOCONF_THEME", "default")
        normalized = candidate.lower()
        return normalized if normalized in cli_ui.THEME_COLORS else "default"

    def cycle_theme(self) -> str:
        current = self.active_theme()
        idx = THEME_NAMES.index(current) if current in THEME_NAMES else 0
        nxt = THEME_NAMES[(idx + 1) % len(THEME_NAMES)]
        self.theme = nxt
        self.status = f"theme: {nxt}"
        return nxt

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
    def search_pool(self) -> list[Entry]:
        return _iter_entries(self.visible_entries)

    @property
    def filtered(self) -> list[Entry]:
        if not self.query.strip():
            return list(self.visible_entries)
        return filter_entries(self.search_pool, self.query)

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
        self.status = ""
        names = [e.name for e in self.visible_entries]
        self.cursor = names.index(left_name) if left_name in names else 0
        return True

    def _decide_run(self, entry: Entry, external: bool, extra_args: Sequence[str] = ()) -> str:
        args_tuple = tuple(extra_args)
        if not entry_applicable(entry, self.platforms):
            self.status = f"{entry.full_name} is not available on this platform"
            return "none"
        if entry.path == ("tui",):
            self.status = "already in the TUI"
            return "none"
        if is_captured_safe(entry.path, args_tuple):
            self.run_entry = entry
            self.run_args = args_tuple
            return "run_external" if external else "run_captured"
        self.pending = entry
        self.pending_action = "run_external"
        self.pending_args = args_tuple
        return "confirm"

    def _open_args_modal(
        self,
        entry: Entry,
        *,
        prefill: str = "",
        hint: str = "",
        required: bool = False,
    ) -> None:
        if not entry_applicable(entry, self.platforms):
            self.status = f"{entry.full_name} is not available on this platform"
            return
        if entry.path == ("tui",):
            self.status = "already in the TUI"
            return
        self.editing_args = True
        self.args_entry = entry
        self.args_text = prefill
        self.args_error = ""
        self.args_hint = hint
        self.args_required = required

    def _handle_args_key(self, key: str) -> str:
        entry = self.args_entry
        if entry is None:
            self.editing_args = False
            return "none"
        if key == "ESC":
            self.editing_args = False
            self.args_entry = None
            self.args_text = ""
            self.args_error = ""
            self.args_hint = ""
            self.args_required = False
            return "none"
        if key == "BACKSPACE":
            self.args_text = self.args_text[:-1]
            self.args_error = ""
            return "none"
        if key == "TAB":
            self.args_text = _complete_arg_token(self.args_text, entry.arg_suggestions)
            self.args_error = ""
            return "none"
        if key == "ENTER":
            try:
                parsed = shlex.split(self.args_text)
            except ValueError as exc:
                self.args_error = str(exc)
                return "none"
            if self.args_required and not parsed:
                self.args_error = f"requires arguments: {self.args_hint or '<args>'}"
                return "none"
            self.editing_args = False
            self.args_entry = None
            self.args_text = ""
            self.args_error = ""
            self.args_hint = ""
            self.args_required = False
            return self._decide_run(entry, external=False, extra_args=parsed)
        if len(key) == 1 and key.isprintable():
            self.args_text += key
            self.args_error = ""
        return "none"

    def handle_key(self, key: str, page: int = 10) -> str:
        """Mutate state for one normalized key; return an action token."""
        self._clamp_cursor()
        prev_path = self.current.path if self.current is not None else None

        if self.show_help:
            self.show_help = False
            return "none"
        if self.editing_args:
            return self._handle_args_key(key)
        if self.pending is not None:
            if key in {"y", "Y", "ENTER"}:
                action = self.pending_action
                self.run_entry = self.pending
                self.run_args = self.pending_args
                self.pending = None
                self.pending_action = ""
                self.pending_args = ()
                return action
            if key in {"n", "N", "ESC"}:
                self.status = f"cancelled: {self.pending.full_name}"
                self.pending = None
                self.pending_action = ""
                self.pending_args = ()
            return "none"

        if self.filtering:
            if key == "ENTER":
                self.filtering = False
            elif key == "ESC":
                self.filtering = False
                self.query = ""
                self.cursor = 0
                self.preview_scroll = 0
            elif key == "BACKSPACE":
                self.query = self.query[:-1]
                self.cursor = 0
                self.preview_scroll = 0
            elif key in {"UP", "DOWN", "PGUP", "PGDN"}:
                pass  # handled by movement below
            elif len(key) == 1 and key.isprintable():
                self.query += key
                self.cursor = 0
                self.preview_scroll = 0
                return "none"
            else:
                return "none"
            if key not in {"UP", "DOWN", "PGUP", "PGDN"}:
                return "none"

        self.status = ""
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
        elif key in {"LEFT", "h", "BACKSPACE"} and self.focus == "list":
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
        elif key in {"DOWN", "j"} and self.focus != "list":
            self._scroll_by(1)
        elif key in {"UP", "k"} and self.focus != "list":
            self._scroll_by(-1)
        elif key == "TAB":
            if self.focus == "list":
                self.focus = "preview"
            elif self.focus == "preview" and self.output:
                self.focus = "output"
            else:
                self.focus = "list"
        elif key == "BTAB":
            if self.focus == "list":
                self.focus = "output" if self.output else "preview"
            elif self.focus == "output":
                self.focus = "preview"
            else:
                self.focus = "list"
        elif key == "/" and self.focus == "list":
            self.filtering = True
        elif key == "?":
            self.show_help = True
        elif key in {"t", "T"}:
            self.cycle_theme()
            return "theme_changed"
        elif key in {"a", "A"} and self.focus != "output":
            entry = self.current
            if entry is not None:
                prefill, hint = _REQUIRED_ARGS_PROMPTS.get(entry.path, ("", ""))
                self._open_args_modal(entry, prefill=prefill, hint=hint, required=False)
        elif key in {"r", "R"} and self._in_output() and self.last_run_path:
            return "rerun_captured"
        elif key in {"f", "F"} and self.focus == "output":
            self.output_follow = not self.output_follow
            self.status = "output follow: on" if self.output_follow else "output follow: paused"
        elif key == "ENTER":
            entry = self.current
            if self.focus == "output" and self._in_output():
                self.focus = "list"
            elif entry is not None:
                if entry.has_children:
                    self.enter_scope(entry)
                    return "none"
                if entry.path in _REQUIRED_ARGS_PROMPTS:
                    prefill, hint = _REQUIRED_ARGS_PROMPTS[entry.path]
                    self._open_args_modal(entry, prefill=prefill, hint=hint, required=True)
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
                self.output_elapsed = None
            elif self.focus != "list":
                self.focus = "list"
            elif self.query:
                self.query = ""
                self.cursor = 0
                self.preview_scroll = 0
            elif self.scope:
                self.go_up()
        elif key == "q":
            if self._in_output():
                self.focus = "list"
                self.output.clear()
                self.output_code = None
                self.output_elapsed = None
            elif self.focus != "list":
                self.focus = "list"
            else:
                return "quit"

        self._clamp_cursor()
        new_path = self.current.path if self.current is not None else None
        if new_path != prev_path:
            self.preview_scroll = 0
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


def _aliases_for(spec: CliSpec, name: str) -> list[str]:
    return [alias for alias, target in spec.aliases().items() if target == name]


def _strip_rendered_header(body_lines: list[str]) -> list[str]:
    """Remove cli_ui.section's leading `== oooconf ...` banner and underline."""
    if len(body_lines) >= 2:
        first = body_lines[0].strip()
        second = body_lines[1].strip()
        if (first.startswith("oooconf") or _SECTION_BANNER_RE.match(first)) and _RULE_LINE_RE.match(second):
            return body_lines[2:]
    return body_lines


def _preview_body_role(line: str) -> str:
    if line.startswith("Usage:"):
        return "usage"
    stripped = line.strip()
    if not stripped:
        return "blank"
    if stripped.startswith("#"):
        return "muted"
    if line.rstrip(":").rstrip() in {
        "Examples",
        "Options",
        "Subcommands",
        "Modes",
        "Values",
        "Aliases",
        "Environment overrides",
        "Global options",
        "Output",
        "Safety",
        "Transport",
        "Hosts",
        "Exit codes",
        "Bars",
        "Themes",
        "Window managers",
    } or (line.endswith(":") and line[:1].isupper() and len(line) < 36):
        return "heading"
    if _HINT_LINE_RE.match(line):
        return "hint"
    return "plain"


def _platform_icon(name: str) -> str:
    key = "apple" if name == "macos" else name
    return _glyph(key) if _nerd_enabled() else ""


def _platform_badges(platforms: Sequence[str]) -> str:
    if not _nerd_enabled():
        return f"[{' '.join(platforms)}]"
    return "  ".join(f"{_platform_icon(p)} {p}" for p in platforms)


def _heading_icon(line: str) -> str:
    if not _nerd_enabled():
        return ""
    key_map = {
        "Examples": "lightbulb",
        "Options": "sliders",
        "Global options": "sliders",
        "Subcommands": "sitemap",
        "Values": "tag",
        "Modes": "sliders",
        "Aliases": "tag",
        "Environment overrides": "key",
        "Safety": "shield",
        "Output": "terminal",
        "Transport": "cloud",
        "Hosts": "cloud",
        "Exit codes": "info",
        "Bars": "bars",
        "Themes": "theme",
        "Window managers": "pane",
    }
    name = key_map.get(line.rstrip(":").strip())
    return _icon_prefix(name) if name else _icon_prefix("pointer")


def _group_icon(group_title: str) -> str:
    if not _nerd_enabled():
        return cli_ui.icon("section")
    key_map = {
        "SETUP": "rocket",
        "INSPECT & VALIDATE": "stethoscope",
        "MANAGE STATE": "lock",
        "SHELL / SECRETS / AGENTS": "terminal",
    }
    return _glyph(key_map.get(group_title.upper(), "sitemap"))


def _cmd_icon(name: str) -> str:
    """Command icon safe for curses cells (BMP Nerd Font <= 0xFFFF in Nerd mode)."""
    if not _nerd_enabled():
        return cli_ui.COMMAND_ICONS_ASCII.get(name, "[cmd]")
    return _CMD_ICONS_NERD_BMP.get(name, _glyph("terminal"))


def _subcommand_icon(entry: Entry) -> str:
    if len(entry.path) == 1:
        return _cmd_icon(entry.path[0])
    if not _nerd_enabled():
        return _glyph("folder") if entry.has_children else _glyph("file")
    name = entry.name
    cmd_backed = {
        "status": "status",
        "doctor": "doctor",
        "install": "install",
        "install-scripts-build": "install",
        "update": "update",
        "komorebi": "komorebi",
        "forgit-aliases": "delta",
        "psfzf-git": "delta",
    }
    if name in cmd_backed:
        return _cmd_icon(cmd_backed[name])
    glyph_map = {
        "mcp": "plug",
        "skills": "star",
        "provider": "cloud",
        "rtk": "bolt",
        "bar": "bars",
        "zebar-config": "bars",
        "zebar": "bars",
        "yabs": "bars",
        "sketchybar": "bars",
        "glazewm": "pane",
        "aerospace": "pane",
        "omniwm": "pane",
        "sync": "refresh",
        "reload": "refresh",
        "detect": "search",
        "inspect": "search",
        "list": "list",
        "ls": "list",
        "view": "eye",
        "add": "plus",
        "inject": "plus",
        "remove": "trash",
        "rm": "trash",
        "del": "trash",
        "login": "sign_in",
        "unlock": "unlock",
        "logout": "sign_out",
        "export": "upload",
        "apply": "check",
        "enabled": "check",
        "disabled": "ban",
        "start": "play",
        "stop": "stop",
        "set": "sliders",
        "init": "sliders",
        "dark": "theme",
        "light": "theme",
        "default": "theme",
        "catppuccin": "theme",
        "gruvbox": "theme",
        "nord": "theme",
        "tokyonight": "theme",
        "noctalia": "theme",
        "prompt": "terminal",
        "prompt-style": "terminal",
        "p10k": "terminal",
        "ohmyposh": "terminal",
        "verbose": "sliders",
        "concise": "sliders",
        "plain": "sliders",
        "forgit": "sliders",
        "silent": "sliders",
        "suggest": "sliders",
        "help": "help",
        "existing": "sliders",
        "quiet": "sliders",
        "typo-handling": "terminal",
        "psfzf-tab": "terminal",
        "poshgit": "terminal",
        "auto-uv-env": "terminal",
        "codex": "terminal",
        "claude": "terminal",
        "qwen": "terminal",
        "cursor-agent": "terminal",
        "opencode": "terminal",
        "aider": "terminal",
        "pi": "terminal",
        "omp": "terminal",
        "command-code": "terminal",
    }
    if name in glyph_map:
        return _glyph(glyph_map[name])
    return _glyph("folder") if entry.has_children else _glyph("file")


def preview_lines(entry: Entry, spec: CliSpec, repo_root: Path, platform: str) -> list[tuple[str, str]]:
    """(text, role) lines for the preview pane: identity, badges, help body."""
    applicable = entry_applicable(entry, _entry_platforms(platform))
    safe_leaf = is_captured_safe(entry.path)
    needs_args = entry.path in _REQUIRED_ARGS_PROMPTS
    if not applicable:
        mode_tag = f"{_icon_prefix('ban')}unavailable"
    elif entry.has_children:
        mode_tag = f"{_icon_prefix('folder_open')}group ({len(entry.children)})"
    elif needs_args:
        mode_tag = f"{_icon_prefix('sliders')}args required"
    elif safe_leaf:
        mode_tag = f"{_icon_prefix('check')}read-only"
    else:
        mode_tag = f"{_icon_prefix('bolt')}mutating"

    badge_parts = [_platform_badges(entry.platforms), entry.handler_id, f"· {entry.group}", f"· {mode_tag}"]
    if len(entry.path) == 1:
        aliases = _aliases_for(spec, entry.name)
        if aliases:
            badge_parts.append(f"· {_icon_prefix('tag')}aliases: {', '.join(aliases)}")

    title_icon = _subcommand_icon(entry)
    lines: list[tuple[str, str]] = [
        (f"{title_icon}  oooconf {entry.full_name}", "title"),
        (entry.description, "desc"),
        ("   ".join(badge_parts), "badge"),
        ("", "blank"),
    ]
    if not applicable:
        lines.append(
            (f"{_icon_prefix('warn')}Not available on this platform ({'/'.join(entry.platforms)} only).", "warn")
        )
    elif entry.has_children:
        child_names = " ".join(child.name for child in entry.children)
        lines.append((f"{_icon_prefix('folder')}{len(entry.children)} subcommands: {child_names}", "info"))
        lines.append(
            (
                f"{_icon_prefix('enter')}Enter opens subcommands · {_icon_prefix('sliders')}a args · "
                f"{_icon_prefix('terminal')}e runs this command in the terminal",
                "hint",
            )
        )
    elif needs_args:
        _prefill, arg_hint = _REQUIRED_ARGS_PROMPTS[entry.path]
        lines.append((f"{_icon_prefix('sliders')}Required arguments: {arg_hint}", "info"))
        lines.append(
            (
                f"{_icon_prefix('enter')}Enter opens arguments prompt · {_icon_prefix('terminal')}e runs in the terminal",
                "hint",
            )
        )
    elif safe_leaf:
        lines.append(
            (
                f"{_icon_prefix('enter')}Enter runs here and shows output · {_icon_prefix('sliders')}a args · "
                f"{_icon_prefix('terminal')}e runs in the terminal",
                "hint",
            )
        )
    else:
        lines.append(
            (
                f"{_icon_prefix('enter')}Enter asks to confirm, then runs in the terminal · "
                f"{_icon_prefix('sliders')}a pass args",
                "hint",
            )
        )

    lines.append(("", "rule"))

    body = render_command(spec, entry.full_name, repo_root, platform=platform) or ""
    used_fallback = False
    if not body:
        node = find_command_node(spec, entry.path)
        if node is not None:
            body = _render_spec_fallback(entry.full_name, node)
            used_fallback = True
        elif entry.is_value and len(entry.path) >= 2:
            parent_node = find_command_node(spec, entry.path[:-1])
            parts = [f"Usage: oooconf {entry.full_name}" + (" [options]" if entry.options else "")]
            if parent_node is not None and parent_node.description:
                parts.extend(["", f"Parent command: {parent_node.description}"])
            if parent_node is not None and parent_node.options:
                parts.append("Options:")
                for opt, desc in parent_node.options.items():
                    parts.append(f"  {opt:<18} {desc}")
            body = "\n".join(parts)
            used_fallback = True
        else:
            parts = [f"Usage: oooconf {entry.full_name}" + (" [options]" if entry.options else "")]
            if entry.children:
                parts[0] += f" <{'|'.join(c.name for c in entry.children)}>"
                parts.append("Subcommands:")
                for child in entry.children:
                    parts.append(f"  {child.name:<18} {child.description}")
            if entry.options:
                parts.append("Options:")
                for opt in entry.options:
                    parts.append(f"  {opt}")
            body = "\n".join(parts)
            used_fallback = True
    body_lines = _strip_rendered_header(strip_ansi(body).splitlines())
    if used_fallback:
        # Header card already displays entry.description; drop duplicate line in fallback body.
        deduped: list[str] = []
        skipped_desc = False
        for line in body_lines:
            if not skipped_desc and line.strip() == entry.description.strip():
                skipped_desc = True
                if deduped and not deduped[-1].strip():
                    deduped.pop()
                continue
            deduped.append(line)
        body_lines = deduped
    for line in body_lines:
        role = _preview_body_role(line)
        if role == "heading":
            lines.append((f"{_heading_icon(line)}{line}", role))
        elif role == "usage":
            lines.append((f"{_icon_prefix('terminal')}{line}", role))
        else:
            lines.append((line, role))
    return lines


# --------------------------------------------------------------------------- #
# Curses rendering (thin shell over the pure state above)
# --------------------------------------------------------------------------- #

# BMP-only Nerd Font command icons (<= 0xFFFF): single UTF-16 WCHAR so
# windows-curses (PDCurses) renders every command icon cleanly without surrogates.
_CMD_ICONS_NERD_BMP: dict[str, str] = {
    "bootstrap": "\uf135",
    "install": "\uf019",
    "deps": "\uf1b2",
    "update": "\uf021",
    "doctor": "\uf0f1",
    "status": "\uf0e4",
    "snapshot": "\uf030",
    "plan": "\uf0cb",
    "apply": "\uf058",
    "rollback": "\uf0e2",
    "dry-run": "\uf06e",
    "version": "\uf02b",
    "delete": "\uf1f8",
    "remove": "\uf127",
    "lock": "\uf023",
    "update-pins": "\uf08d",
    "completions": "\uf11c",
    "link": "\uf0c1",
    "shell": "\uf120",
    "color": "\uf1fc",
    "delta": "\uf1d3",
    "secrets": "\uf084",
    "env": "\uf1de",
    "agents": "\uf085",
    "fleet": "\uf233",
    "wm": "\uf2d0",
    "komorebi": "\uf009",
    "minimal": "\uf0e7",
    "tui": "\uf108",
    "check": "\uf0f1",
    "preview": "\uf06e",
    "upgrade": "\uf021",
}

_TUI_GLYPHS_NERD = {
    "pointer": "\uf105",
    "chevron_down": "\uf107",
    "arrow_left": "\uf060",
    "arrow_right": "\uf061",
    "arrow_up": "\uf062",
    "arrow_down": "\uf063",
    "folder": "\uf07b",
    "folder_open": "\uf07c",
    "file": "\uf15b",
    "check": "\uf00c",
    "warn": "\uf071",
    "fail": "\uf057",
    "info": "\uf05a",
    "dot": "\uf111",
    "keyboard": "\uf11c",
    "help": "\uf059",
    "search": "\uf002",
    "filter": "\uf0b0",
    "terminal": "\uf120",
    "clock": "\uf017",
    "theme": "\uf1fc",
    "enter": "\uf149",
    "pane": "\uf0db",
    "power": "\uf011",
    "linux": "\uf17c",
    "apple": "\uf179",
    "windows": "\uf17a",
    "list": "\uf0ca",
    "eye": "\uf06e",
    "pause": "\uf04c",
    "play": "\uf04b",
    "stop": "\uf04d",
    "refresh": "\uf021",
    "sliders": "\uf1de",
    "tag": "\uf02b",
    "bolt": "\uf0e7",
    "ban": "\uf05e",
    "shield": "\uf132",
    "plug": "\uf1e6",
    "star": "\uf005",
    "cloud": "\uf0c2",
    "sign_in": "\uf090",
    "unlock": "\uf09c",
    "sign_out": "\uf08b",
    "plus": "\uf055",
    "trash": "\uf1f8",
    "upload": "\uf093",
    "bars": "\uf0c9",
    "sitemap": "\uf0e8",
    "lightbulb": "\uf0eb",
    "key": "\uf084",
    "rocket": "\uf135",
    "stethoscope": "\uf0f1",
    "lock": "\uf023",
}
_TUI_GLYPHS_ASCII = {
    "pointer": ">",
    "chevron_down": "v",
    "arrow_left": "<-",
    "arrow_right": "->",
    "arrow_up": "^",
    "arrow_down": "v",
    "folder": "[+]",
    "folder_open": "[+]",
    "file": "[.]",
    "check": "[ok]",
    "warn": "[!]",
    "fail": "[x]",
    "info": "[i]",
    "dot": "*",
    "keyboard": "keys",
    "help": "?",
    "search": "/",
    "filter": "/",
    "terminal": "term",
    "clock": "clk",
    "theme": "theme",
    "enter": "Enter",
    "pane": "pane",
    "power": "q",
    "linux": "linux",
    "apple": "macos",
    "windows": "win",
    "list": "list",
    "eye": "view",
    "pause": "pause",
    "play": "play",
    "stop": "stop",
    "refresh": "sync",
    "sliders": "args",
    "tag": "tag",
    "bolt": "run",
    "ban": "n/a",
    "shield": "safe",
    "plug": "mcp",
    "star": "skill",
    "cloud": "cloud",
    "sign_in": "in",
    "unlock": "open",
    "sign_out": "out",
    "plus": "+",
    "trash": "del",
    "upload": "exp",
    "bars": "bar",
    "sitemap": "tree",
    "lightbulb": "ex",
    "key": "env",
    "rocket": "setup",
    "stethoscope": "check",
    "lock": "lock",
}


_IN_CURSES = False


def _nerd_enabled() -> bool:
    if os.environ.get("OOOCONF_ASCII") == "1":
        return False
    if _IN_CURSES and sys.platform == "win32":
        # windows-curses writes directly via Win32 Unicode Console API (UTF-16),
        # independent of sys.stdout pipe/codepage state.
        return True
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
        return {"tl": "╭", "tr": "╮", "bl": "╰", "br": "╯", "h": "─", "v": "│", "thumb": "┃"}
    return {"tl": "+", "tr": "+", "bl": "+", "br": "+", "h": "-", "v": "|", "thumb": "#"}


_PAIR_OK = False
_PAIRS: dict[str, int] = {}
_LOW_COLOR = False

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
    "rule": "muted",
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


def _ansi16_roles(theme_name: str | None, colors_count: int) -> dict[str, int]:
    """Theme-aware 8/16-color palette for terminals like Windows PDCurses."""
    key = (theme_name or os.environ.get("OOOCONF_THEME", "default")).lower()
    section_map = {
        "gruvbox": curses.COLOR_YELLOW,
        "noctalia": curses.COLOR_MAGENTA,
        "nord": curses.COLOR_CYAN,
        "catppuccin": curses.COLOR_BLUE,
        "tokyonight": curses.COLOR_BLUE,
        "default": curses.COLOR_CYAN,
    }
    muted_color = 8 if colors_count >= 16 else curses.COLOR_WHITE
    return {
        "section": section_map.get(key, curses.COLOR_CYAN),
        "info": curses.COLOR_CYAN,
        "ok": curses.COLOR_GREEN,
        "warn": curses.COLOR_YELLOW,
        "fail": curses.COLOR_RED,
        "muted": muted_color,
        "hint": curses.COLOR_CYAN,
    }


def _color_allowed() -> bool:
    mode = os.environ.get("OOOCONF_COLOR", "").lower()
    if mode in {"0", "false", "never"} or os.environ.get("NO_COLOR") is not None:
        return False
    if _IN_CURSES:
        return True
    return cli_ui.supports_color_output()


def _init_colors(theme_name: str | None = None) -> None:
    global _PAIR_OK, _PAIRS, _LOW_COLOR
    _PAIRS = {}
    _PAIR_OK = False
    _LOW_COLOR = False
    if not _CURSES_AVAILABLE or not curses.has_colors():
        return
    if not _color_allowed():
        return
    try:
        curses.start_color()
        bg = -1
        try:
            curses.use_default_colors()
        except Exception:
            bg = getattr(curses, "COLOR_BLACK", 0)
        if curses.COLORS < 256:
            _LOW_COLOR = curses.COLORS < 16
            roles = _ansi16_roles(theme_name, curses.COLORS)
        else:
            palette = cli_ui.THEME_COLORS.get(theme_name.lower()) if theme_name else None
            roles = _palette_roles(palette)
        for i, (role, color) in enumerate(roles.items(), start=1):
            curses.init_pair(i, int(color), bg)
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
        if role in _BOLD_ROLES:
            attr |= bold
        elif _LOW_COLOR and role in _DIM_ROLES:
            attr |= getattr(curses, "A_DIM", 0)
        return attr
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


def _scrollbar_span(offset: int, page: int, total: int, track_h: int) -> tuple[int, int] | None:
    """Compute (start_row, thumb_height) within a scrollbar track, or None if not needed."""
    if total <= page or track_h <= 0 or page <= 0:
        return None
    thumb_h = max(1, min(track_h, round(track_h * page / total)))
    max_off = max(1, total - page)
    clamped = max(0, min(offset, max_off))
    start = round((track_h - thumb_h) * clamped / max_off)
    return start, thumb_h


def _draw_panel(
    win: Any,
    rect: Rect,
    title: str,
    right_label: str = "",
    role: str = "muted",
    *,
    right_role: str | None = None,
    scroll: tuple[int, int, int] | None = None,
) -> Rect:
    if rect.h < 3 or rect.w < 8:
        return rect
    for y in range(rect.y, rect.y + rect.h):
        _add(win, y, rect.x, " " * rect.w, 0, rect.w)
    chars = _frame_chars()
    inner_w = max(0, rect.w - 2)
    left_piece = truncate(f" {title} ", inner_w) if title else ""
    right_drawn_x: int | None = None
    right_piece = ""
    if right_label:
        candidate = f" {right_label} "
        if display_width(left_piece) + display_width(candidate) <= inner_w:
            gap = inner_w - display_width(left_piece) - display_width(candidate)
            middle = left_piece + chars["h"] * gap + candidate
            right_piece = candidate
            right_drawn_x = rect.x + 1 + display_width(left_piece) + gap
        else:
            middle = left_piece + chars["h"] * max(0, inner_w - display_width(left_piece))
    else:
        middle = left_piece + chars["h"] * max(0, inner_w - display_width(left_piece))
    border_attr = _attr(role)
    _add(win, rect.y, rect.x, chars["tl"] + middle + chars["tr"], border_attr, rect.w)
    if right_role and right_piece and right_drawn_x is not None:
        _add(win, rect.y, right_drawn_x, right_piece, _attr(right_role), display_width(right_piece))

    track_h = max(0, rect.h - 2)
    thumb = _scrollbar_span(*scroll, track_h) if scroll is not None else None
    thumb_attr = _attr("section" if role == "muted" else role)
    for row_idx in range(track_h):
        y = rect.y + 1 + row_idx
        _add(win, y, rect.x, chars["v"], border_attr)
        if thumb is not None and thumb[0] <= row_idx < thumb[0] + thumb[1]:
            _add(win, y, rect.x + rect.w - 1, chars["thumb"], thumb_attr)
        else:
            _add(win, y, rect.x + rect.w - 1, chars["v"], border_attr)
    _add(win, rect.y + rect.h - 1, rect.x, chars["bl"] + chars["h"] * inner_w + chars["br"], border_attr, rect.w)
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


def _entry_label(entry: Entry, state: AppState) -> str:
    if not state.query.strip():
        return entry.name
    rel_path = entry.path[len(state.scope) :] if entry.path[: len(state.scope)] == state.scope else entry.path
    if len(rel_path) <= 1:
        return entry.name
    sep = f" {_glyph('pointer')} "
    return sep.join(rel_path)


def _format_sidebar_line(marker: str, icon: str, label: str, suffix: str, width: int) -> str:
    """Format a sidebar row with right-aligned suffix when width allows."""
    left = f"{marker}{icon} {label}"
    if not suffix:
        return left
    avail = width - display_width(left) - display_width(suffix)
    if avail >= 1:
        return f"{left}{' ' * avail}{suffix}"
    return f"{left} {suffix}"


def _output_line_role(line: str) -> str:
    stripped = line.strip()
    if not stripped:
        return "blank"
    if stripped.startswith(("[fail]", "[error]", "\uf057", "FAIL:", "ERROR:", "[stopped")):
        return "fail"
    if stripped.startswith(("[warn]", "\uf071", "WARN:")):
        return "warn"
    if stripped.startswith(("[ok]", "\uf00c", "PASS:", "OK:")):
        return "ok"
    if stripped.startswith(("[info]", "\uf05a", "INFO:")):
        return "info"
    if stripped.startswith(("==", "\uf054")) or _RULE_LINE_RE.match(stripped):
        return "section"
    return "plain"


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
        _add(win, y + i, x, vert, _attr("section"))
        _add(win, y + i, x + w - 1, vert, _attr("section"))
    _add(win, y + h - 1, x, bl + horiz * max(0, w - 2) + br, _attr("section"), w)
    for i, (text, role) in enumerate(lines[: h - 2]):
        if i == 0 and title_icon:
            text = f"{title_icon} {text}"
        _add(win, y + 1 + i, x + 2, text, _attr(role), w - 4)


HELP_LINES: tuple[tuple[str, str], ...] = (
    ("Keys", "title"),
    ("  ↑ ↓ / j k      move · PgUp PgDn · g G top/bottom", "plain"),
    ("  Enter / →      open subcommands, or run a leaf command", "plain"),
    ("  ← / h / Bksp   back to the parent command list", "plain"),
    ("  /              fuzzy filter across commands & subcommands", "plain"),
    ("  a              run selected command with custom args (Tab completes)", "plain"),
    ("  e              run the selected command in the terminal", "plain"),
    ("  Tab / S-Tab    cycle focus: list ↔ preview ↔ output", "plain"),
    ("  r / f          in output: re-run command · toggle follow", "plain"),
    ("  t              cycle color theme live", "plain"),
    ("  ?              this help · q quit · Ctrl-C stop a run", "plain"),
    ("", "blank"),
    ("Read-only leaves (and --dry-run/--check) run here; mutating ones ask first.", "muted"),
    ("Theme: OOOCONF_THEME · Icons: OOOCONF_ASCII=1 · No color: NO_COLOR", "muted"),
)


def _help_lines() -> list[tuple[str, str]]:
    if not _nerd_enabled():
        return list(HELP_LINES)
    g = _TUI_GLYPHS_NERD
    return [
        ("Keys", "title"),
        (f"  {g['arrow_up']}{g['arrow_down']}  j / k         move · PgUp PgDn · g G top/bottom", "plain"),
        (f"  {g['enter']}   Enter / {g['arrow_right']}     open subcommands, or run a leaf command", "plain"),
        (f"  {g['arrow_left']}   h / Bksp      back to the parent command list", "plain"),
        (f"  {g['search']}   /             fuzzy filter across commands & subcommands", "plain"),
        (f"  {g['sliders']}   a             run selected command with custom args (Tab completes)", "plain"),
        (f"  {g['terminal']}   e             run the selected command in the terminal", "plain"),
        (f"  {g['pane']}   Tab / S-Tab   cycle focus: list ↔ preview ↔ output", "plain"),
        (f"  {g['refresh']}   r / f         in output: re-run command · toggle follow", "plain"),
        (f"  {g['theme']}   t             cycle color theme live", "plain"),
        (f"  {g['help']}   ? / q         this help · {g['power']} quit · {g['stop']} Ctrl-C stop a run", "plain"),
        ("", "blank"),
        (f"  {g['shield']} Read-only leaves (and --dry-run/--check) run here; mutating ones ask first.", "muted"),
        (f"  {g['theme']} Theme: OOOCONF_THEME · Icons: OOOCONF_ASCII=1 · No color: NO_COLOR", "muted"),
    ]


def _footer_hint(state: AppState, max_width: int | None = None) -> tuple[str, str]:
    """Context-sensitive key hint and its color role."""
    g = _TUI_GLYPHS_NERD if _nerd_enabled() else _TUI_GLYPHS_ASCII
    caret = "▌" if _nerd_enabled() else "_"
    if state.editing_args:
        return (
            f" {_icon_prefix('sliders')}args · {_icon_prefix('arrow_right')}Tab complete · "
            f"{g['enter']} run · {_icon_prefix('fail')}Esc cancel ",
            "info",
        )
    if state.filtering:
        return (
            f" {g['search']} filter: /{state.query}{caret}   {g['enter']} done · {g['arrow_left']} clear · "
            f"{g['arrow_up']}{g['arrow_down']} move ",
            "muted",
        )
    if state.running:
        follow_icon = _icon_prefix("play" if state.output_follow else "pause")
        return (
            f" {_icon_prefix('terminal')}running… · {g['arrow_up']}{g['arrow_down']} scroll · "
            f"{follow_icon}f follow · {_icon_prefix('stop')}Ctrl-C stop ",
            "warn",
        )
    if state._in_output():
        follow_state = "on" if state.output_follow else "paused"
        follow_icon = _icon_prefix("play" if state.output_follow else "pause")
        return (
            f" {g['arrow_left']} back to list · {g['arrow_up']}{g['arrow_down']} scroll · "
            f"{_icon_prefix('refresh')}r re-run · {follow_icon}f follow ({follow_state}) ",
            "muted",
        )
    if state.status:
        return f" {_icon_prefix('info')}{state.status} ", "warn"
    if state.focus == "preview":
        return (
            f" {g['arrow_up']}{g['arrow_down']} scroll preview · PgUp/PgDn page · "
            f"{_icon_prefix('sliders')}a args · {_icon_prefix('pane')}Tab list · {g['help']} help ",
            "muted",
        )
    entry = state.current
    parts: list[tuple[str, int]] = []  # (label, priority: lower drops first when narrow)
    if state.scope:
        parts.append((f"{g['arrow_left']} back", 5))
    parts.append((f"{g['arrow_up']}{g['arrow_down']} navigate", 5))
    parts.append((f"{g['search']} filter", 4))
    if entry is not None and entry.has_children:
        parts.append((f"{g['enter']} open subcommands", 5))
    elif entry is not None and entry.path in _REQUIRED_ARGS_PROMPTS:
        parts.append((f"{g['enter']} enter args", 5))
    elif entry is not None and is_captured_safe(entry.path):
        parts.append((f"{g['enter']} run here", 5))
    elif entry is not None:
        parts.append((f"{g['enter']} run in terminal", 5))
    parts.append((f"{_icon_prefix('sliders')}a args", 2))
    parts.append((f"{_icon_prefix('terminal')}terminal", 3))
    parts.append((f"{_icon_prefix('pane')}pane", 1))
    parts.append((f"{_icon_prefix('theme')}t theme", 0))
    parts.append((f"{g['help']} help", 5))
    parts.append((f"{g['power']} quit", 5))

    kept = list(parts)
    if max_width is not None:
        for drop_prio in range(4):
            rendered = " " + " · ".join(label for label, _p in kept) + " "
            if display_width(rendered) <= max_width:
                break
            kept = [(label, prio) for label, prio in kept if prio > drop_prio]
    return " " + " · ".join(label for label, _p in kept) + " ", "muted"


def _wrap_preview(entry: Entry, spec: CliSpec, repo_root: Path, platform: str, width: int) -> list[tuple[str, str]]:
    lines = preview_lines(entry, spec, repo_root, platform)
    rule_char = "─" if _nerd_enabled() else "-"
    wrapped: list[tuple[str, str]] = []
    for text, role in lines:
        if role == "rule":
            wrapped.append((rule_char * max(1, width), "muted"))
        else:
            wrapped.extend((chunk, role) for chunk in (word_wrap(text, width) if text else [""]))
    return wrapped


def _wrap_output(output: Sequence[str], width: int) -> list[tuple[str, str]]:
    wrapped: list[tuple[str, str]] = []
    for line in output:
        role = _output_line_role(line)
        chunks = wrap_hard(line, width) or [""]
        wrapped.extend((chunk, role) for chunk in chunks)
    return wrapped


def draw(win: Any, state: AppState, spec: CliSpec, repo_root: Path, platform: str) -> None:
    rows, cols = win.getmaxyx()
    if rows < 3 or cols < 10:
        return
    header, sidebar, preview, footer = compute_layout(cols, rows)
    theme = state.active_theme()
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

    # Sidebar layout & scroll pre-computation so the panel border draws the scrollbar.
    shown = state.filtered
    total_count = len(state.search_pool) if state.query.strip() else len(state.visible_entries)
    if state.scope:
        crumb = f"{_icon_prefix('folder_open')}" + f" {_glyph('pointer')} ".join(("oooconf", *state.scope))
    else:
        crumb = f"{_icon_prefix('list')}COMMANDS"
    count = f"{len(shown)}/{total_count}"
    body_rows = _sidebar_rows(state)
    inner_h_est = max(1, side_rect.h - 2)
    filter_rows = 1 if (state.query or state.filtering) else 0
    visible_h = max(1, inner_h_est - filter_rows)
    cursor_row = next((i for i, r in enumerate(body_rows) if r[2] == state.cursor), 0)
    state.list_offset = max(0, min(state.list_offset, max(0, len(body_rows) - visible_h)))
    if cursor_row < state.list_offset:
        state.list_offset = cursor_row
    elif cursor_row >= state.list_offset + visible_h:
        state.list_offset = cursor_row - visible_h + 1

    side_role = "section" if state.focus == "list" else "muted"
    inner = _draw_panel(
        win,
        side_rect,
        crumb,
        count,
        role=side_role,
        scroll=(state.list_offset, visible_h, len(body_rows)),
    )
    row_y = inner.y
    if state.query or state.filtering:
        caret = "▌" if _nerd_enabled() else "_"
        prompt = f"{_icon_prefix('filter')}/{state.query}" + (caret if state.filtering else "")
        _add(win, row_y, inner.x, prompt, _attr("info"), inner.w)
        row_y += 1
    visible_h = max(1, inner.y + inner.h - row_y)
    for slot in range(visible_h):
        i = state.list_offset + slot
        if i >= len(body_rows):
            break
        kind, payload, idx = body_rows[i]
        y = row_y + slot
        if kind == "group":
            assert isinstance(payload, str)
            _add(win, y, inner.x, f"{_group_icon(payload)} {payload}", _attr("group"), inner.w)
            continue
        assert isinstance(payload, Entry)
        entry = payload
        is_current = idx == state.cursor
        selected = is_current and state.focus == "list"
        dim = not entry_applicable(entry, state.platforms)
        marker = f"{_glyph('pointer')} " if is_current else "  "
        icon = _subcommand_icon(entry)
        suffix_parts: list[str] = []
        if entry.has_children:
            suffix_parts.append(f"{_glyph('pointer')}{len(entry.children)}")
        if dim:
            if _nerd_enabled():
                suffix_parts.append(f"{_platform_icon(entry.platforms[0])} {entry.platforms[0]}")
            else:
                suffix_parts.append(f"·{entry.platforms[0]}")
        suffix = " ".join(suffix_parts)
        label = _entry_label(entry, state)
        text = _format_sidebar_line(marker, icon, label, suffix, max(1, inner.w - 1))
        if selected:
            _add(win, y, inner.x, _pad(" " + text, inner.w), _attr("selected"), inner.w)
        elif is_current:
            _add(win, y, inner.x + 1, text, _attr("info"), inner.w - 1)
        else:
            _add(win, y, inner.x + 1, text, _attr("muted" if dim else "plain"), inner.w - 1)
    if not shown:
        _add(
            win,
            row_y,
            inner.x + 1,
            f"{_icon_prefix('warn')}no match — Esc clears filter",
            _attr("warn"),
            inner.w - 1,
        )

    # Preview / output pane
    output_active = state._in_output() and (state.output or state.running or state.output_code is not None)
    pane_w_est = max(1, preview_rect.w - 4)
    pane_h_est = max(1, preview_rect.h - 2)
    if output_active:
        wrapped_out = _wrap_output(state.output, pane_w_est)
        out_body_h = max(1, pane_h_est - 1)
        if state.output_follow:
            state.output_scroll = max(0, len(wrapped_out) - out_body_h)
        max_out_scroll = max(0, len(wrapped_out) - out_body_h)
        state.output_scroll = min(state.output_scroll, max_out_scroll)
        panel_title = f"{_icon_prefix('terminal')}Output"
        if state.running:
            panel_right = f"{_icon_prefix('play')}running"
            right_role = "warn"
            pane_role = "warn"
        elif state.output_code is not None:
            status_icon = _icon_prefix("check" if state.output_code == 0 else "fail")
            follow_tag = "" if state.output_follow else f" · {_icon_prefix('pause')}paused"
            panel_right = f"{status_icon}exit {state.output_code}{follow_tag}"
            right_role = "ok" if state.output_code == 0 else "fail"
            pane_role = "section" if state.focus == "output" else "muted"
        else:
            panel_right = ""
            right_role = None
            pane_role = "section" if state.focus == "output" else "muted"
        pane_inner = _draw_panel(
            win,
            preview_rect,
            panel_title,
            panel_right,
            role=pane_role,
            right_role=right_role,
            scroll=(state.output_scroll, out_body_h, len(wrapped_out)),
        )
        _draw_output(win, state, pane_inner.x, pane_inner.y, pane_inner.w, pane_inner.h, wrapped=wrapped_out)
    else:
        current = state.current
        wrapped_prev = _wrap_preview(current, spec, repo_root, platform, pane_w_est) if current is not None else []
        max_prev_scroll = max(0, len(wrapped_prev) - pane_h_est)
        state.preview_scroll = min(state.preview_scroll, max_prev_scroll)
        panel_title = f"{_icon_prefix('eye')}Preview"
        if len(wrapped_prev) > pane_h_est:
            end_line = min(len(wrapped_prev), state.preview_scroll + pane_h_est)
            panel_right = f"{state.preview_scroll + 1}-{end_line}/{len(wrapped_prev)}"
        else:
            panel_right = ""
        pane_role = "section" if state.focus == "preview" else "muted"
        pane_inner = _draw_panel(
            win,
            preview_rect,
            panel_title,
            panel_right,
            role=pane_role,
            scroll=(state.preview_scroll, pane_h_est, len(wrapped_prev)),
        )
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
                wrapped=wrapped_prev,
            )

    # Footer
    hint, hint_role = _footer_hint(state, max_width=cols)
    _add(win, footer.y, 0, _pad(hint, cols), _attr(hint_role), cols)

    caret = "▌" if _nerd_enabled() else "_"
    if state.show_help:
        _draw_modal(win, cols, rows, _help_lines(), 80, title_icon=_icon_prefix("keyboard").strip())
    if state.editing_args and state.args_entry is not None:
        suggestions = state.args_entry.arg_suggestions
        chips = "  ".join(suggestions[:8]) + ("  …" if len(suggestions) > 8 else "") if suggestions else "(none)"
        modal_lines: list[tuple[str, str]] = [
            (f"Arguments for oooconf {state.args_entry.full_name}", "title"),
            ("", "blank"),
            (f"{_glyph('pointer')} {state.args_text}{caret}", "info"),
            ("", "blank"),
        ]
        if state.args_hint:
            modal_lines.append((f"{_icon_prefix('info')}Usage hint: {state.args_hint}", "muted"))
        modal_lines.append((f"{_icon_prefix('tag')}Options/values: {chips}", "muted"))
        if state.args_error:
            modal_lines.append((f"{_icon_prefix('warn')}{state.args_error}", "fail"))
        else:
            modal_lines.append(
                (
                    f"  {_icon_prefix('arrow_right')}Tab complete   {_icon_prefix('enter')}Enter run   "
                    f"{_icon_prefix('fail')}Esc cancel",
                    "hint",
                )
            )
        _draw_modal(win, cols, rows, modal_lines, 74, title_icon=_icon_prefix("sliders").strip())
    if state.pending is not None:
        cmd_line = state.pending.full_name
        if state.pending_args:
            cmd_line = f"{cmd_line} {shlex.join(state.pending_args)}"
        _draw_modal(
            win,
            cols,
            rows,
            [
                (f"Run oooconf {cmd_line}?", "title"),
                ("", "blank"),
                ("This may change files or state and runs in", "plain"),
                ("your terminal, with its own prompts.", "plain"),
                ("", "blank"),
                (f"  {_icon_prefix('check')}y / Enter   run      {_icon_prefix('fail')}n / Esc   cancel", "warn"),
            ],
            64,
            title_icon=_icon_prefix("warn").strip(),
        )
    win.refresh()


def _draw_preview(
    win,
    state,
    entry,
    spec,
    repo_root,
    platform,
    x,
    y,
    w,
    h,
    *,
    wrapped: list[tuple[str, str]] | None = None,
) -> None:
    if wrapped is None:
        wrapped = _wrap_preview(entry, spec, repo_root, platform, w)
    max_scroll = max(0, len(wrapped) - h)
    state.preview_scroll = min(state.preview_scroll, max_scroll)
    for slot in range(h):
        i = state.preview_scroll + slot
        if i >= len(wrapped):
            break
        text, role = wrapped[i]
        _add(win, y + slot, x, text, _attr(role), w)


def _draw_output(
    win,
    state,
    x,
    y,
    w,
    h,
    *,
    wrapped: list[tuple[str, str]] | None = None,
) -> None:
    frame = SPINNER_FRAMES if _nerd_enabled() else ASCII_SPINNER_FRAMES
    tick = int(time.monotonic() * 10) % len(frame)
    title = state.output_title or "output"
    if state.running:
        elapsed = (
            f" ({_icon_prefix('clock')}{_format_duration(max(0.0, time.monotonic() - state.output_started))})"
            if state.output_started
            else ""
        )
        _add(
            win,
            y,
            x,
            f"{frame[tick]} {title} — running{elapsed}  {_icon_prefix('stop')}Ctrl-C stop",
            _attr("warn"),
            w,
        )
        body_y = y + 1
    else:
        role = "ok" if state.output_code == 0 else "fail"
        status_prefix = _icon_prefix("check" if state.output_code == 0 else "fail")
        elapsed = (
            f" ({_icon_prefix('clock')}{_format_duration(state.output_elapsed)})"
            if state.output_elapsed is not None
            else ""
        )
        _add(win, y, x, f"{status_prefix}{title} — exit {state.output_code}{elapsed}", _attr(role), w)
        body_y = y + 1
    body_h = max(1, h - 1)
    if wrapped is None:
        wrapped = _wrap_output(state.output, w)
    if not wrapped and not state.running:
        _add(win, body_y, x, f"{_icon_prefix('info')}(no output)", _attr("muted"), w)
        return
    if state.output_follow:
        state.output_scroll = max(0, len(wrapped) - body_h)
    max_scroll = max(0, len(wrapped) - body_h)
    state.output_scroll = min(state.output_scroll, max_scroll)
    for slot in range(body_h):
        i = state.output_scroll + slot
        if i >= len(wrapped):
            break
        text, line_role = wrapped[i]
        _add(win, body_y + slot, x, text, _attr(line_role), w)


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
    btab = getattr(curses, "KEY_BTAB", None)
    if isinstance(btab, int):
        mapping[btab] = "BTAB"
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


def _run_captured(
    win,
    state: AppState,
    argv: list[str],
    name: str,
    ctx: _Ctx,
    *,
    path: tuple[str, ...] = (),
    extra_args: tuple[str, ...] = (),
) -> str:
    state.output = []
    display_name = f"{name} {shlex.join(extra_args)}" if extra_args else name
    state.output_title = f"oooconf {display_name}"
    state.output_code = None
    state.output_follow = True
    state.output_scroll = 0
    state.output_started = time.monotonic()
    state.output_elapsed = None
    state.running = True
    state.focus = "output"
    state.status = ""
    if path:
        state.last_run_path = path
        state.last_run_args = extra_args
        state.last_run_name = name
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
            state.output_elapsed = max(0.0, time.monotonic() - state.output_started)
            state.running = False
            break
        draw(win, state, ctx.spec, ctx.repo_root, ctx.platform)
        try:
            raw = _tui._read_key(win)
        except Exception:
            raw = -1
        if raw == -1:
            continue
        k = _key_name(raw)
        if k == "CTRL_C" or raw == ord("q"):
            proc.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired):
                state.output_code = proc.wait(timeout=5)
            if state.output_code is None:
                proc.kill()
                state.output_code = proc.wait()
            state.output_elapsed = max(0.0, time.monotonic() - state.output_started)
            state.running = False
            state.output.append(f"[stopped — exit {state.output_code}]")
            result = "none"
            break
        rows, _cols = win.getmaxyx()
        page = max(1, (rows - 4) // 2)
        if k in {"UP", "k"}:
            state._scroll_by(-1)
        elif k in {"DOWN", "j"}:
            state._scroll_by(1)
        elif k == "PGUP":
            state.output_scroll = max(0, state.output_scroll - page)
            state.output_follow = False
        elif k == "PGDN":
            state.output_scroll += page
        elif k in {"g", "HOME"}:
            state.output_scroll = 0
            state.output_follow = False
        elif k in {"G", "END"}:
            state.output_follow = True
        elif k in {"f", "F"}:
            state.output_follow = not state.output_follow
    state.status = f"{display_name} finished (exit {state.output_code})"
    with contextlib.suppress(Exception):
        # Keep non-blocking 100ms timeout so bare ESC lookahead in _read_key never blocks.
        win.timeout(100)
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
        curses.set_escdelay(25)
    with contextlib.suppress(Exception):
        curses.curs_set(0)
    stdscr.keypad(True)
    stdscr.timeout(100)
    _init_colors(state.active_theme())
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
        if action == "theme_changed":
            _init_colors(state.active_theme())
        elif action == "quit":
            return 0
        elif action == "rerun_captured" and state.last_run_path:
            argv = build_command_argv(
                state.last_run_path,
                ctx.repo_root,
                map_platform(ctx.platform),
                extra_args=state.last_run_args,
            )
            _run_captured(
                stdscr,
                state,
                argv,
                state.last_run_name or " ".join(state.last_run_path),
                ctx,
                path=state.last_run_path,
                extra_args=state.last_run_args,
            )
        else:
            entry = state.run_entry or state.current
            extra = state.run_args
            if entry is not None and action == "run_external":
                state.run_entry = None
                state.run_args = ()
                argv = build_command_argv(entry.path, ctx.repo_root, map_platform(ctx.platform), extra_args=extra)
                label = f"{entry.full_name} {shlex.join(extra)}" if extra else entry.full_name
                raise _ExternalRun(argv, label)
            if entry is not None and action == "run_captured":
                state.run_entry = None
                state.run_args = ()
                argv = build_command_argv(entry.path, ctx.repo_root, map_platform(ctx.platform), extra_args=extra)
                _run_captured(
                    stdscr,
                    state,
                    argv,
                    entry.full_name,
                    ctx,
                    path=entry.path,
                    extra_args=extra,
                )
        draw(stdscr, state, ctx.spec, ctx.repo_root, ctx.platform)


def map_platform(platform: str) -> str:
    if platform in {"windows", "unix"}:
        return platform
    return "windows" if sys.platform == "win32" else "unix"


def run_tui(spec: CliSpec, repo_root: Path, platform: str) -> int:
    global _IN_CURSES
    entries = build_entries(spec)
    state = AppState(entries=entries)
    ctx = _Ctx(spec=spec, repo_root=repo_root, platform=platform)
    prev_override = cli_ui._UI_OVERRIDE
    prev_in_curses = _IN_CURSES
    cli_ui.set_ui_override(True)
    _IN_CURSES = True
    try:
        while True:
            try:
                return curses.wrapper(lambda s: _curses_main(s, ctx, state))
            except _ExternalRun as external:
                print(f"\n{_glyph('pointer')} oooconf {external.name}  (in your terminal)\n")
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
                state.output_elapsed = None
                state.focus = "list"
                continue
    finally:
        _IN_CURSES = prev_in_curses
        cli_ui.set_ui_override(prev_override)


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
