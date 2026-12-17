#!/usr/bin/env python3
from __future__ import annotations

import argparse
import base64
import difflib
import getpass
import os
import shlex
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

SCRIPTS_CLI_DIR = Path(__file__).resolve().parents[1] / "cli"
if str(SCRIPTS_CLI_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_CLI_DIR))

import bitwarden_cli as bw_cli  # noqa: E402
import cli_ui  # noqa: E402
from cli_ui import bullet, colorize, kv, section_fancy, separator, spacer, status  # noqa: E402
from cli_ui import path as ui_path  # noqa: E402
from private_files import ensure_private_directory, write_private_atomic  # noqa: E402

SPINNER_FRAMES = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")
ASCII_SPINNER_FRAMES = ("|", "/", "-", "\\")
_NERD_UNLOCKED = "\U000f033f"
_NERD_LOCKED = "\U000f033e"
_NERD_KEY = "\U000f0306"


def _glyph(nerd: str, fallback: str) -> str:
    if cli_ui.supports_nerd_font_output() and cli_ui.can_encode(nerd):
        return nerd
    return fallback


class _StepSpinner:
    """Transient braille spinner on interactive terminals during network calls."""

    def __init__(self, label: str) -> None:
        self._label = label
        self._stream = cli_ui.console_stream()
        self._interactive = bool(getattr(self._stream, "isatty", lambda: False)())
        self._frames = SPINNER_FRAMES if cli_ui.can_encode(SPINNER_FRAMES[0]) else ASCII_SPINNER_FRAMES
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._frame = 0

    def __enter__(self) -> _StepSpinner:
        if self._interactive:
            self._thread = threading.Thread(target=self._run, name="secrets-spinner", daemon=True)
            self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1)
            self._stream.write("\r\x1b[K")
            self._stream.flush()

    def _run(self) -> None:
        while not self._stop.wait(0.08):
            frame = self._frames[self._frame % len(self._frames)]
            self._frame += 1
            text = f"{colorize(frame, 'hint')} {colorize(self._label, 'muted')}"
            self._stream.write(f"\r{text}\x1b[K")
            self._stream.flush()


def _format_vault_badge(vault_status: str, storage: str | None = None) -> tuple[str, str]:
    """Return (role, formatted label) for a vault status string."""
    storage_part = f" {colorize(f'({storage} storage)', 'muted')}" if storage else ""
    if vault_status == "unlocked":
        badge = _glyph(_NERD_UNLOCKED, "unlocked")
        label = f"{badge} unlocked" if badge != "unlocked" else "unlocked"
        return "ok", f"{colorize(label, 'ok', bold=True)}{storage_part}"
    if vault_status == "locked":
        badge = _glyph(_NERD_LOCKED, "locked")
        label = f"{badge} locked" if badge != "locked" else "locked"
        return "warn", f"{colorize(label, 'warn', bold=True)}{storage_part}"
    return "warn", f"{colorize(vault_status, 'warn', bold=True)}{storage_part}"


def _format_bw_ref(value: str) -> str:
    """Highlight bw:// selector while dimming the UUID."""
    prefix = "bw://item/"
    if not value.startswith(prefix):
        return colorize(value, "info")
    remainder = value[len(prefix) :]
    if "/" not in remainder:
        return colorize(value, "muted")
    item_id, selector = remainder.split("/", 1)
    return f"{colorize(prefix + item_id + '/', 'muted')}{colorize(selector, 'info')}"


DEFAULT_TEMPLATE_RELATIVE_PATH = Path("home/.config/ooodnakov/secrets/env.template")
DEFAULT_CONFIG_RELATIVE_PATH = Path(".config/ooodnakov")
DEFAULT_LOCAL_RELATIVE_PATH = Path(".config/ooodnakov/local")


def _xdg_data_home() -> Path:
    if os.name == "nt":
        return Path.home() / ".local/share"
    xdg_data = os.environ.get("XDG_DATA_HOME", "").strip()
    return Path(xdg_data).expanduser() if xdg_data else Path.home() / ".local/share"


def _read_first_config_line(path: Path) -> str:
    if not path.is_file():
        return ""
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if line and not line.startswith("#"):
            return line
    return ""


def resolve_default_bw_server() -> str:
    """Resolve Bitwarden/Vaultwarden server URL from env, data-home, local file, or empty string."""
    env_server = os.environ.get("OOODNAKOV_BW_SERVER", "").strip()
    if env_server:
        return env_server

    candidates = (
        _xdg_data_home() / "ooodnakov-config" / "bw-server",
        Path.home() / DEFAULT_LOCAL_RELATIVE_PATH / "bw-server",
    )
    for candidate in candidates:
        value = _read_first_config_line(candidate)
        if value:
            return value

    return ""


DEFAULT_BW_SERVER = resolve_default_bw_server()
SECRETS_SUBCOMMANDS = ("sync", "doctor", "login", "unlock", "list", "status", "logout", "add", "remove")
SECRETS_SUBCOMMAND_ALIASES = {
    "ls": "list",
    "rm": "remove",
    "del": "remove",
}


@dataclass
class SecretEntry:
    key: str
    value: str
    line_number: int


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="oooconf secrets",
        description="Render local shell env files from a tracked secrets template.",
    )
    parser.add_argument(
        "--repo-root",
        default=os.environ.get("OOODNAKOV_REPO_ROOT"),
        help="Repo root that contains the tracked secrets template.",
    )

    subparsers = parser.add_subparsers(dest="command", required=False)

    sync = subparsers.add_parser("sync", help="Render local secret env files.")
    sync.add_argument(
        "--backend",
        default=os.environ.get("OOODNAKOV_SECRETS_BACKEND", "bw"),
        choices=("bw",),
        help="Secret backend to resolve reference values.",
    )
    sync.add_argument(
        "--template",
        help="Override the tracked template path.",
    )
    sync.add_argument(
        "--force",
        action="store_true",
        help="Rewrite generated files even when the content is unchanged.",
    )
    sync.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview the sync without writing files.",
    )

    doctor = subparsers.add_parser("doctor", help="Check secret sync prerequisites.")
    doctor.add_argument(
        "--backend",
        default=os.environ.get("OOODNAKOV_SECRETS_BACKEND", "bw"),
        choices=("bw",),
        help="Secret backend to check.",
    )
    doctor.add_argument(
        "--template",
        help="Override the tracked template path.",
    )

    login = subparsers.add_parser("login", help="Configure Bitwarden server and start login.")
    login.add_argument(
        "--server",
        default=resolve_default_bw_server(),
        help="Bitwarden or Vaultwarden server URL.",
    )
    login.add_argument(
        "--method",
        choices=("auto", "password", "apikey"),
        default="auto",
        help="Login method. auto prompts in interactive terminals.",
    )
    login.add_argument(
        "--client-id",
        help="Bitwarden API key client ID (BW_CLIENTID).",
    )
    login.add_argument(
        "--client-secret",
        help="Bitwarden API key client secret (BW_CLIENTSECRET).",
    )

    unlock = subparsers.add_parser("unlock", help="Unlock Bitwarden and persist vault keys or print BW_SESSION.")
    unlock.add_argument(
        "password",
        nargs="?",
        help="Optional Bitwarden password. When provided, save the unlocked keys locally for later syncs.",
    )
    unlock.add_argument(
        "--shell",
        choices=("sh", "zsh", "bash", "pwsh"),
        default=detect_shell_kind(),
        help="Shell syntax to emit.",
    )
    unlock.add_argument(
        "--raw",
        action="store_true",
        help="Print only the unlocked session token.",
    )

    list_parser = subparsers.add_parser("list", help="List secrets from the tracked template.")
    list_parser.add_argument(
        "--template",
        help="Override the tracked template path.",
    )
    list_parser.add_argument(
        "--resolved",
        action="store_true",
        help="Resolve bw:// references from the unlocked vault.",
    )
    list_parser.add_argument(
        "--backend",
        default=os.environ.get("OOODNAKOV_SECRETS_BACKEND", "bw"),
        choices=("bw",),
        help="Secret backend for --resolved.",
    )

    status_parser = subparsers.add_parser("status", help="Show sync status of local secret env files.")
    status_parser.add_argument(
        "--template",
        help="Override the tracked template path.",
    )

    subparsers.add_parser("logout", help="Lock vault and revoke Bitwarden session.")

    add_parser = subparsers.add_parser("add", help="Add a secret entry to the tracked template.")
    add_parser.add_argument("key", help="Environment variable name (e.g. GITHUB_TOKEN).")
    add_parser.add_argument("value", help="Plain value or bw://item/<id>/selector reference.")
    add_parser.add_argument(
        "--template",
        help="Override the tracked template path.",
    )

    remove_parser = subparsers.add_parser("remove", help="Remove a secret entry from the tracked template.")
    remove_parser.add_argument("key", help="Environment variable name to remove.")
    remove_parser.add_argument(
        "--template",
        help="Override the tracked template path.",
    )

    argv = sys.argv[1:]
    normalized_argv, requested_command = normalize_subcommand_argv(argv)
    if (
        requested_command
        and requested_command not in SECRETS_SUBCOMMANDS
        and requested_command not in SECRETS_SUBCOMMAND_ALIASES
    ):
        suggestion = suggest_subcommand(requested_command)
        if suggestion:
            parser.error(f"unknown command: {requested_command}\nDid you mean: {suggestion}")
        parser.error(f"unknown command: {requested_command}")

    args = parser.parse_args(normalized_argv)
    if args.command is None:
        args.command = "status"
        args.template = None
    if args.command == "unlock":
        args.explicit_shell = "--shell" in argv
        args.explicit_raw = "--raw" in argv
    return args


def normalize_subcommand_argv(argv: list[str]) -> tuple[list[str], str | None]:
    normalized = list(argv)
    index = 0
    while index < len(normalized):
        arg = normalized[index]
        if arg == "--repo-root":
            index += 2
            continue
        if arg.startswith("-"):
            index += 1
            continue
        normalized[index] = SECRETS_SUBCOMMAND_ALIASES.get(arg, arg)
        return normalized, arg
    return normalized, None


def suggest_subcommand(command: str) -> str | None:
    candidates = list(SECRETS_SUBCOMMANDS) + list(SECRETS_SUBCOMMAND_ALIASES)
    matches = difflib.get_close_matches(command, candidates, n=1, cutoff=0.6)
    if matches:
        return SECRETS_SUBCOMMAND_ALIASES.get(matches[0], matches[0])
    return None


def detect_shell_kind() -> str:
    shell = os.environ.get("SHELL", "")
    shell_name = Path(shell).name.lower()
    if shell_name in {"bash", "zsh"}:
        return shell_name
    if "pwsh" in shell_name or "powershell" in shell_name:
        return "pwsh"
    return "sh"


def resolve_repo_root(repo_root: str | None) -> Path:
    if repo_root:
        return Path(repo_root).expanduser().resolve()
    return Path(__file__).resolve().parent.parent


def resolve_template_path(repo_root: Path, template_override: str | None) -> Path:
    if template_override:
        return Path(template_override).expanduser().resolve()
    return (repo_root / DEFAULT_TEMPLATE_RELATIVE_PATH).resolve()


def parse_template(template_path: Path) -> list[SecretEntry]:
    entries: list[SecretEntry] = []
    for line_number, raw_line in enumerate(template_path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ValueError(f"{template_path}:{line_number}: expected KEY=VALUE")
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key:
            raise ValueError(f"{template_path}:{line_number}: missing variable name")
        entries.append(SecretEntry(key=key, value=strip_matching_quotes(value), line_number=line_number))
    return entries


def strip_matching_quotes(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        return value[1:-1]
    return value


def resolve_value(entry: SecretEntry, backend: str, cache: dict[str, dict] | None = None) -> str:
    if entry.value.startswith("bw://"):
        if backend != "bw":
            raise ValueError(f"unsupported backend for secret reference: {backend}")
        return bw_cli.resolve_reference(entry.value, entry.key, cache)
    return entry.value


def format_missing_bw_references(
    missing_item_ids: set[str],
    references_by_item_id: dict[str, list[str]],
) -> str:
    lines = [
        "Bitwarden items referenced by the tracked template were not found in the current vault:",
    ]
    for item_id in sorted(missing_item_ids):
        keys = ", ".join(sorted(references_by_item_id.get(item_id, []))) or "<unknown>"
        lines.append(f"  - {keys}: {item_id}")
    lines.append("Update the `bw://item/...` references in the template or log into the intended vault.")
    return "\n".join(lines)


def shell_assignment(key: str, value: str) -> str:
    return f"export {key}={shlex.quote(value)}"


_PS_UNSAFE_QUOTES = ("\u2018", "\u2019", "\u201a", "\u201b")


def powershell_assignment(key: str, value: str) -> str:
    if "\n" in value or "\r" in value or any(quote in value for quote in _PS_UNSAFE_QUOTES):
        b64 = base64.b64encode(value.encode("utf-8")).decode("ascii")
        return f"$env:{key} = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String('{b64}'))"
    escaped = value.replace("'", "''")
    return f"$env:{key} = '{escaped}'"


LOCAL_OVERRIDES_START = "# --- LOCAL OVERRIDES START ---"
LOCAL_OVERRIDES_END = "# --- LOCAL OVERRIDES END ---"
_LOCAL_DEFAULT_COMMENT = "# Add machine-specific env vars here. This section is preserved across syncs."


def extract_local_overrides(content: str) -> list[str]:
    """Extract user lines between LOCAL_OVERRIDES markers (exclusive)."""
    start = content.find(LOCAL_OVERRIDES_START)
    if start == -1:
        return []
    end = content.find(LOCAL_OVERRIDES_END, start)
    if end == -1:
        return []
    block_start = start + len(LOCAL_OVERRIDES_START)
    block = content[block_start:end].strip()
    if not block:
        return []
    # Filter out the default comment — only keep user-added lines.
    return [line for line in block.splitlines() if line != _LOCAL_DEFAULT_COMMENT]


def render_zsh(resolved_entries: list[tuple[str, str]], backend: str, template_path: Path) -> str:
    lines = [
        "# Generated by `oooconf secrets sync`.",
        "# Do not commit plaintext secrets. Update the tracked template instead.",
        f"# Source template: {template_path}",
        f"# Backend: {backend}",
        "",
    ]
    for key, value in resolved_entries:
        lines.append(shell_assignment(key, value))
    lines.append("")
    return "\n".join(lines)


def render_ps1(resolved_entries: list[tuple[str, str]], backend: str, template_path: Path) -> str:
    lines = [
        "# Generated by `oooconf secrets sync`.",
        "# Do not commit plaintext secrets. Update the tracked template instead.",
        f"# Source template: {template_path}",
        f"# Backend: {backend}",
        "",
    ]
    for key, value in resolved_entries:
        lines.append(powershell_assignment(key, value))
    lines.append("")
    return "\n".join(lines)


def resolve_entries_for_sync(entries: list[SecretEntry], backend: str) -> list[tuple[str, str]]:
    # Pre-fetch all needed Bitwarden items in a single batch call.
    cache: dict[str, dict] = {}
    fetched_count = 0
    started = time.monotonic()
    if backend == "bw":
        item_ids = set()
        references_by_item_id: dict[str, list[str]] = {}
        for entry in entries:
            if entry.value.startswith("bw://"):
                try:
                    item_id, _ = bw_cli.parse_reference(entry.value)
                    item_ids.add(item_id)
                    references_by_item_id.setdefault(item_id, []).append(entry.key)
                except (ValueError, RuntimeError):
                    pass  # will error during resolution with proper context
        if item_ids:
            total_ids = len(item_ids)
            with _StepSpinner(f"Syncing {total_ids} Bitwarden item(s) from vault..."):
                cache = bw_cli.fetch_items(item_ids)
            missing_item_ids = item_ids - set(cache.keys())
            if missing_item_ids:
                raise RuntimeError(format_missing_bw_references(missing_item_ids, references_by_item_id))
            fetched_count = total_ids

    resolved_entries: list[tuple[str, str]] = []
    for entry in entries:
        resolved_entries.append((entry.key, resolve_value(entry, backend, cache)))

    elapsed = time.monotonic() - started
    count_text = colorize(str(len(resolved_entries)), "info", bold=True)
    if fetched_count:
        items_text = colorize(str(fetched_count), "info", bold=True)
        timing = colorize(f"({elapsed:.2f}s)", "muted")
        status("ok", f"Fetched {items_text} Bitwarden item(s) and resolved {count_text} variable(s) {timing}")
    else:
        status("ok", f"Resolved {count_text} variable(s)")
    return resolved_entries


def write_file(path: Path, content: str, force: bool) -> str:
    created = not path.exists()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)

    if not created:
        existing = path.read_text(encoding="utf-8")
        overrides = extract_local_overrides(existing)
        # Append LOCAL OVERRIDES section
        content += LOCAL_OVERRIDES_START + "\n"
        content += "# Add machine-specific env vars here. This section is preserved across syncs.\n"
        for line in overrides:
            content += line + "\n"
        content += LOCAL_OVERRIDES_END + "\n"
        if existing == content and not force:
            # Refresh mtime so `secrets status` knows the file was verified against the latest template.
            os.utime(path, None)
            return "unchanged"
    else:
        content += LOCAL_OVERRIDES_START + "\n"
        content += "# Add machine-specific env vars here. This section is preserved across syncs.\n"
        content += LOCAL_OVERRIDES_END + "\n"
    write_private_atomic(path, content)
    return "created" if created else "updated"


def sync_command(args: argparse.Namespace, repo_root: Path) -> int:
    template_path = resolve_template_path(repo_root, args.template)
    if not template_path.is_file():
        status("fail", f"Template not found: {ui_path(template_path)}")
        return 1

    entries = parse_template(template_path)
    home = Path.home()
    local_root = home / DEFAULT_LOCAL_RELATIVE_PATH
    zsh_path = local_root / "env.zsh"
    ps1_path = local_root / "env.ps1"

    title = "Secrets Sync (dry-run)" if args.dry_run else "Secrets Sync"
    section_fancy("secrets", title)
    kv("Template", ui_path(template_path))
    kv("Backend", f"{args.backend} {colorize('(native)', 'muted')}")
    kv("Targets", f"{ui_path(zsh_path)}{colorize(', ', 'muted')}{ui_path(ps1_path)}")
    spacer()

    resolved_entries = resolve_entries_for_sync(entries, args.backend)
    zsh_content = render_zsh(resolved_entries, args.backend, template_path)
    ps1_content = render_ps1(resolved_entries, args.backend, template_path)

    if args.dry_run:
        bullet(f"Would render: {ui_path(zsh_path)}")
        bullet(f"Would render: {ui_path(ps1_path)}")
        separator()
        status("ok", "Dry run complete.")
        return 0

    ensure_private_directory(local_root)
    zsh_status = write_file(zsh_path, zsh_content, args.force)
    ps1_status = write_file(ps1_path, ps1_content, args.force)
    for file_status, target in ((zsh_status, zsh_path), (ps1_status, ps1_path)):
        role = "ok" if file_status in {"created", "updated"} else "info"
        badge = colorize(f"{file_status:<9}", role, bold=role == "ok")
        status(role, f"{badge} {ui_path(target)}")
    separator()
    status("ok", "Secrets sync complete.")
    return 0


_SENSITIVE_LOCAL_FILENAMES = ("env.zsh", "env.ps1", "bw-session", "bw-state.json")


def _check_repo_secret_leaks(repo_root: Path) -> list[str]:
    """Fail only if sensitive local files are tracked by git or unignored in the repo tree."""
    problems: list[str] = []
    local_dir = Path.home() / DEFAULT_LOCAL_RELATIVE_PATH
    is_git_repo = (repo_root / ".git").exists()

    for filename in _SENSITIVE_LOCAL_FILENAMES:
        rel_path = Path("home/.config/ooodnakov/local") / filename
        candidate = repo_root / rel_path
        if not candidate.exists():
            continue

        if is_git_repo:
            rel_posix = rel_path.as_posix()
            tracked = subprocess.run(
                ["git", "-C", str(repo_root), "ls-files", "--error-unmatch", "--", rel_posix],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            if tracked.returncode == 0:
                problems.append(f"plaintext secret file is tracked by git: {rel_posix}")
                continue
            ignored = subprocess.run(
                ["git", "-C", str(repo_root), "check-ignore", "-q", "--", rel_posix],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            if ignored.returncode != 0:
                problems.append(f"plaintext secret file in repo tree is not gitignored: {rel_posix}")
            continue

        # Outside a git repo (e.g. synthetic test tree), allow the file only when it is the
        # exact same symlinked path as `~/.config/ooodnakov/local/<filename>`.
        expected_local = local_dir / filename
        try:
            same_file = expected_local.exists() and candidate.resolve() == expected_local.resolve()
        except OSError:
            same_file = False
        if not same_file:
            problems.append(f"plaintext local env file is present in the repo tree: {candidate}")

    return problems


def doctor_command(args: argparse.Namespace, repo_root: Path) -> int:
    template_path = resolve_template_path(repo_root, args.template)
    problems: list[str] = []

    section_fancy("doctor", "Secrets Doctor")
    kv("Template", ui_path(template_path))
    kv("Backend", f"{args.backend} {colorize('(native)', 'muted')}")
    spacer()

    if not template_path.is_file():
        problem = f"missing tracked template: {template_path}"
        problems.append(problem)
        status("fail", problem)
    else:
        status("ok", f"Template readable: {ui_path(template_path)}")

    leak_problems = _check_repo_secret_leaks(repo_root)
    if leak_problems:
        for problem in leak_problems:
            problems.append(problem)
            status("fail", problem)
    else:
        status("ok", "Git tree is clean (no tracked or unignored secret files)")

    if args.backend == "bw":
        bw_problems = check_bw_status()
        if bw_problems:
            for problem in bw_problems:
                problems.append(problem)
                status("fail", problem)
        else:
            vault_state = bw_cli.status()
            role, badge = _format_vault_badge(str(vault_state.get("status", "unknown")), vault_state.get("storage"))
            server_url = vault_state.get("serverUrl") or resolve_default_bw_server()
            sep = _glyph("·", "-")
            server_part = f" {colorize(sep, 'muted')} {colorize(server_url, 'muted')}" if server_url else ""
            status(role, f"Vault: {badge}{server_part}")

    local_root = Path.home() / DEFAULT_LOCAL_RELATIVE_PATH
    for local_path in (local_root / "env.zsh", local_root / "env.ps1"):
        if not local_path.exists():
            problem = f"local rendered env file is missing: {local_path}"
            problems.append(problem)
            status("fail", problem)
        else:
            status("ok", f"Synced file present: {ui_path(local_path)}")

    separator()
    if problems:
        status("fail", f"Secrets doctor found {len(problems)} issue(s).")
        return 1

    status("ok", "Secrets doctor passed.")
    return 0


def unlock_after_login() -> bool:
    """Prompt once for master password after API-key login and persist unlocked vault keys."""
    try:
        password = getpass.getpass("Bitwarden master password (unlock vault): ")
    except (EOFError, KeyboardInterrupt):
        print("", file=sys.stderr)
        status("warn", "Vault unlock skipped. Run `oooconf secrets unlock` when ready.")
        return False

    try:
        bw_cli.unlock_raw(password, persist=True)
    except bw_cli.BitwardenError as exc:
        status("fail", str(exc))
        status("hint", "Login succeeded, but the vault stays locked. Run `oooconf secrets unlock`.")
        return False

    vault_state = bw_cli.status()
    storage = vault_state.get("storage", "keyring")
    status("ok", f"Vault unlocked and persisted ({storage} storage).")
    return True


def login_command(args: argparse.Namespace) -> int:
    section_fancy("lock", "Secrets Login")
    if getattr(args, "client_secret", None):
        status(
            "warn",
            "Supplying --client-secret on the command line exposes secrets in process lists; "
            "use BW_CLIENTSECRET or the interactive prompt instead.",
        )

    server = (args.server or "").strip().rstrip("/")
    if not server:
        status(
            "fail",
            "No Bitwarden/Vaultwarden server URL is configured. Pass `--server URL`, "
            "set `OOODNAKOV_BW_SERVER`, or configure `{DATA_HOME}/ooodnakov-config/bw-server` "
            "or `~/.config/ooodnakov/local/bw-server`.",
        )
        return 1
    try:
        config_result = bw_cli.config_server(server)
    except bw_cli.BitwardenError as exc:
        status("fail", str(exc))
        return 1
    if config_result != 0:
        return config_result

    interactive = sys.stdin.isatty() and sys.stdout.isatty()
    env = os.environ.copy()
    method = args.method

    if method == "auto":
        if interactive:
            method = prompt_login_method(
                default_method="apikey" if env.get("BW_CLIENTID") and env.get("BW_CLIENTSECRET") else "password"
            )
            status("info", f"Selected login method: {method}")
        else:
            method = "apikey" if env.get("BW_CLIENTID") and env.get("BW_CLIENTSECRET") else "password"

    try:
        if method == "apikey":
            client_id = args.client_id or env.get("BW_CLIENTID")
            client_secret = args.client_secret or env.get("BW_CLIENTSECRET")

            if not client_id and interactive:
                client_id = input("Bitwarden client ID (BW_CLIENTID): ").strip()
            if not client_secret and interactive:
                client_secret = getpass.getpass("Bitwarden client secret (BW_CLIENTSECRET): ").strip()

            if not client_id or not client_secret:
                status(
                    "fail",
                    "API key login requires BW_CLIENTID and BW_CLIENTSECRET. "
                    "Provide --client-id/--client-secret or export both env vars.",
                )
                return 1

            env["BW_CLIENTID"] = client_id
            env["BW_CLIENTSECRET"] = client_secret
            status("info", "Attempting Bitwarden API key login...")
            login_result = bw_cli.login_apikey(env, server=server)
        else:
            status("info", "Attempting Bitwarden email/password login...")
            login_result = bw_cli.login_password(server=server)
    except bw_cli.BitwardenError as exc:
        status("fail", str(exc))
        return 1

    if login_result != 0:
        return login_result

    vault_state = bw_cli.status(env)
    if vault_state.get("status") == "unlocked":
        storage = vault_state.get("storage", "keyring")
        status("ok", f"Vault unlocked and persisted ({storage} storage).")
    elif interactive:
        unlock_after_login()
    else:
        status("hint", "Vault is locked after login. Run `oooconf secrets unlock` in an interactive shell.")
    return 0


def prompt_login_method(default_method: str) -> str:
    options = {
        "1": "password",
        "2": "apikey",
        "password": "password",
        "email": "password",
        "email-password": "password",
        "apikey": "apikey",
        "api": "apikey",
        "clientid": "apikey",
        "client-id": "apikey",
    }
    default_choice = "2" if default_method == "apikey" else "1"

    status("info", "Choose Bitwarden login method:")
    status("hint", "  1) email/password")
    status("hint", "  2) clientid/clientsecret (API key)")

    while True:
        try:
            raw = input(f"Method [1/2] (default {default_choice}): ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print("", file=sys.stderr)
            return default_method

        if not raw:
            return default_method
        method = options.get(raw)
        if method:
            return method
        status("warn", "Invalid selection. Enter 1 or 2.")


def unlock_command(args: argparse.Namespace) -> int:
    should_persist = bool(args.password) or (not args.explicit_shell and not args.explicit_raw)
    if should_persist:
        section_fancy("lock", "Secrets Unlock")
        password = args.password
        if password is None:
            try:
                password = getpass.getpass("Bitwarden password: ")
            except (EOFError, KeyboardInterrupt):
                status("warn", "Unlock cancelled.")
                return 1
        elif password:
            status(
                "warn",
                "Supplying a password on the command line exposes secrets in process lists; "
                "use the interactive prompt or BW_PASSWORD instead.",
            )
        try:
            bw_cli.unlock_raw(password, persist=True)
        except bw_cli.BitwardenError as exc:
            status("fail", str(exc))
            return 1
        vault_state = bw_cli.status()
        storage = vault_state.get("storage", "keyring")
        status("ok", f"Vault unlocked and persisted ({storage} storage).")
        return 0

    try:
        token = bw_cli.unlock_raw(persist=False)
    except bw_cli.BitwardenError as exc:
        status("fail", str(exc))
        return 1

    if args.raw:
        print(token)
        return 0

    if args.shell == "pwsh":
        print(powershell_assignment("BW_SESSION", token))
    else:
        print(f"export BW_SESSION={shlex.quote(token)}")
    return 0


def check_bw_status() -> list[str]:
    problems: list[str] = []
    try:
        state = bw_cli.status()
    except RuntimeError as exc:
        problems.append(str(exc))
        return problems

    current_server = (state.get("serverUrl") or "").rstrip("/")
    expected_server = resolve_default_bw_server().rstrip("/")
    if expected_server and current_server and current_server != expected_server:
        problems.append(
            f"Bitwarden client is pointed at {current_server}, expected {expected_server}. "
            f"Run `oooconf secrets login --server {expected_server}` if needed."
        )

    status_value = state.get("status")
    if status_value == "unauthenticated":
        problems.append("Bitwarden is not logged in. Run `oooconf secrets login`.")
    elif status_value == "locked":
        problems.append("Bitwarden vault is locked. Run `oooconf secrets unlock` before syncing.")

    return problems


def list_command(args: argparse.Namespace, repo_root: Path) -> int:
    template_path = resolve_template_path(repo_root, args.template)
    if not template_path.is_file():
        status("fail", f"Template not found: {ui_path(template_path)}")
        return 1

    entries = parse_template(template_path)
    if not entries:
        status("info", "No secrets defined in template.")
        return 0

    section_fancy("secrets", "Secrets List")
    kv("Template", ui_path(template_path))
    kv("Entries", colorize(str(len(entries)), "info", bold=True))
    spacer()

    cache: dict[str, dict] | None = None
    if args.resolved and args.backend == "bw":
        item_ids: set[str] = set()
        for entry in entries:
            if entry.value.startswith("bw://"):
                try:
                    item_id, _ = bw_cli.parse_reference(entry.value)
                    item_ids.add(item_id)
                except (ValueError, RuntimeError):
                    pass
        if item_ids:
            try:
                with _StepSpinner(f"Resolving {len(item_ids)} Bitwarden item(s)..."):
                    cache = bw_cli.fetch_items(item_ids)
            except (RuntimeError, ValueError):
                cache = None

    key_glyph = _glyph(_NERD_KEY, "-")
    plain_glyph = cli_ui.icon("bullet")
    eq = colorize("=", "muted")
    for entry in entries:
        is_bw_ref = entry.value.startswith("bw://")
        key_rendered = colorize(entry.key, "info", bold=True)
        if args.resolved and is_bw_ref:
            try:
                resolved = resolve_value(entry, args.backend, cache)
                masked = "*" * min(len(resolved), 12)
                print(
                    f"  {colorize(cli_ui.icon('ok'), 'ok', bold=True)} "
                    f"{key_rendered}{eq}{colorize(masked, 'ok')}  {colorize('(resolved)', 'muted')}"
                )
            except (RuntimeError, ValueError) as exc:
                print(
                    f"  {colorize(cli_ui.icon('fail'), 'fail', bold=True)} "
                    f"{key_rendered}{eq}{colorize('<error>', 'fail')}  {colorize(f'({exc})', 'muted')}"
                )
        elif is_bw_ref:
            print(f"  {colorize(key_glyph, 'hint')} {key_rendered}{eq}{_format_bw_ref(entry.value)}")
        else:
            print(f"  {colorize(plain_glyph, 'muted')} {key_rendered}{eq}{colorize(entry.value, 'muted')}")

    return 0


def status_command(args: argparse.Namespace, repo_root: Path) -> int:
    template_path = resolve_template_path(repo_root, args.template)
    home = Path.home()
    local_root = home / DEFAULT_LOCAL_RELATIVE_PATH
    zsh_path = local_root / "env.zsh"
    ps1_path = local_root / "env.ps1"

    if not template_path.is_file():
        status("fail", f"Template not found: {ui_path(template_path)}")
        return 1

    template_mtime = template_path.stat().st_mtime
    problems: list[str] = []

    section_fancy("status", "Secrets Status")
    kv("Template", ui_path(template_path))
    kv("Backend", f"{os.environ.get('OOODNAKOV_SECRETS_BACKEND', 'bw')} {colorize('(native)', 'muted')}")
    spacer()

    for local_path in (zsh_path, ps1_path):
        if not local_path.exists():
            status("fail", f"{ui_path(local_path)}: {colorize('missing', 'fail', bold=True)}")
            problems.append(f"{local_path.name} is not synced")
        else:
            local_mtime = local_path.stat().st_mtime
            if local_mtime < template_mtime:
                status(
                    "warn",
                    f"{ui_path(local_path)}: {colorize('stale', 'warn', bold=True)} "
                    f"{colorize('(template updated after last sync)', 'muted')}",
                )
                problems.append(f"{local_path.name} is stale")
            else:
                status("ok", f"{ui_path(local_path)}: {colorize('up to date', 'ok', bold=True)}")

    vault_unlocked = False
    try:
        vault_state = bw_cli.status()
        vault_status = str(vault_state.get("status", "unknown"))
        storage = vault_state.get("storage")
        role, badge = _format_vault_badge(vault_status, storage)
        server_url = vault_state.get("serverUrl") or resolve_default_bw_server()
        sep = _glyph("·", "-")
        server_part = f" {colorize(sep, 'muted')} {colorize(server_url, 'muted')}" if server_url else ""
        if vault_status == "unlocked":
            vault_unlocked = True
            status("ok", f"Vault: {badge}{server_part}")
        elif vault_status == "locked":
            status("warn", f"Vault: {badge}{server_part}")
            problems.append("Vault is locked. Run `oooconf secrets unlock`.")
        else:
            status(role, f"Vault: {badge}{server_part}")
    except RuntimeError as exc:
        status("fail", f"Vault status: error checking ({exc})")
        problems.append(f"Vault status check failed: {exc}")

    spacer()
    if problems:
        section_fancy("doctor", "Issues")
        for problem in problems:
            bullet(problem)
        return 1

    separator()
    if vault_unlocked:
        status("ok", "All synced and unlocked.")
    else:
        status("ok", "Local env files are synced.")
    return 0


def logout_command() -> int:
    section_fancy("lock", "Secrets Logout")
    lock_result = bw_cli.lock()
    if lock_result != 0:
        return lock_result

    logout_result = bw_cli.logout()
    bw_cli.clear_session()
    if logout_result == 0:
        status("ok", "Logged out and cleared local Bitwarden state.")
    return logout_result


def add_command(args: argparse.Namespace, repo_root: Path) -> int:
    import re

    if not re.match(r"^[A-Z_][A-Z0-9_]*$", args.key):
        status("fail", f"Invalid key name: {args.key}. Use UPPER_SNAKE_CASE letters.")
        return 1

    template_path = resolve_template_path(repo_root, args.template)
    if not template_path.is_file():
        status("fail", f"Template not found: {ui_path(template_path)}")
        return 1

    lines = template_path.read_text(encoding="utf-8").splitlines()
    # Check for duplicate
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("#") or not stripped:
            continue
        if "=" in stripped and stripped.split("=", 1)[0].strip() == args.key:
            status("fail", f"Key already exists in template: {args.key}")
            return 1

    # Insert after header comments, before first non-comment entry (or at end)
    insert_at = 0
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("#") or not stripped:
            insert_at = i + 1
        else:
            break

    lines.insert(insert_at, f"{args.key}={args.value}")
    template_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    status("ok", f"Added {args.key}={args.value}")
    status("info", f"Template: {ui_path(template_path)}")
    return 0


def remove_command(args: argparse.Namespace, repo_root: Path) -> int:
    template_path = resolve_template_path(repo_root, args.template)
    if not template_path.is_file():
        status("fail", f"Template not found: {ui_path(template_path)}")
        return 1

    lines = template_path.read_text(encoding="utf-8").splitlines()
    found = False
    new_lines = []
    for line in lines:
        stripped = line.strip()
        if "=" in stripped and stripped.split("=", 1)[0].strip() == args.key:
            found = True
            continue
        new_lines.append(line)

    if not found:
        status("fail", f"Key not found in template: {args.key}")
        return 1

    template_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    status("ok", f"Removed {args.key}")
    status("info", f"Template: {ui_path(template_path)}")
    return 0


def main() -> int:
    args = parse_args()
    repo_root = resolve_repo_root(args.repo_root)

    # Keep `unlock --shell`/`--raw` pure stdout for `eval` / `Invoke-Expression`.
    machine_output = args.command == "unlock" and (
        getattr(args, "explicit_shell", False) or getattr(args, "explicit_raw", False)
    )
    if not machine_output:
        cli_ui.enable_console_ui()

    try:
        if args.command == "sync":
            return sync_command(args, repo_root)
        if args.command == "doctor":
            return doctor_command(args, repo_root)
        if args.command == "login":
            return login_command(args)
        if args.command == "unlock":
            return unlock_command(args)
        if args.command == "list":
            return list_command(args, repo_root)
        if args.command == "status":
            return status_command(args, repo_root)
        if args.command == "logout":
            return logout_command()
        if args.command == "add":
            return add_command(args, repo_root)
        if args.command == "remove":
            return remove_command(args, repo_root)
        raise ValueError(f"unsupported command: {args.command}")
    except (RuntimeError, ValueError) as exc:
        status("fail", str(exc))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
