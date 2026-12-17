#!/usr/bin/env python3
"""Manage machine-local environment variables for oooconf."""

from __future__ import annotations

import argparse
import base64
import getpass
import os
import re
import shlex
import sys
import tempfile
from pathlib import Path

SCRIPTS_CLI_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_CLI_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_CLI_DIR))

import bitwarden_cli as bw_cli  # noqa: E402
import cli_ui  # noqa: E402
from cli_ui import colorize, error, section_fancy, status  # noqa: E402
from cli_ui import path as ui_path  # noqa: E402

START = "# --- LOCAL OVERRIDES START ---"
END = "# --- LOCAL OVERRIDES END ---"
KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_PS_UNSAFE_QUOTES = ("\u2018", "\u2019", "\u201a", "\u201b")


def powershell_assignment(key: str, value: str) -> str:
    if "\n" in value or "\r" in value or any(quote in value for quote in _PS_UNSAFE_QUOTES):
        b64 = base64.b64encode(value.encode("utf-8")).decode("ascii")
        return f"$env:{key} = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String('{b64}'))"
    ps_value = value.replace("'", "''")
    return f"$env:{key} = '{ps_value}'"


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(
        prog="oooconf env",
        description="Add or update a variable in machine-local env files.",
    )
    result.add_argument("key", nargs="?", help="Environment variable name")
    result.add_argument("value", nargs="?", help="Environment variable value")
    result.add_argument(
        "--secrets",
        action="store_true",
        help="also upload the value to Bitwarden as a secure note",
    )
    result.add_argument(
        "--config-home",
        help=argparse.SUPPRESS,
        default=os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config"),
    )
    return result


def replace_override(content: str, key: str, line: str) -> str:
    lines = content.splitlines()
    if START not in lines or END not in lines or lines.index(START) > lines.index(END):
        if lines and lines[-1]:
            lines.append("")
        lines.extend([START, "# Machine-local values managed by oooconf env.", END])
    start, end = lines.index(START), lines.index(END)
    patterns = (f"export {key}=", f"$env:{key} = ")
    block = [candidate for candidate in lines[start + 1 : end] if not candidate.startswith(patterns)]
    block.append(line)
    return "\n".join(lines[: start + 1] + block + lines[end:]) + "\n"


def write_override(path: Path, key: str, line: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = path.read_text(encoding="utf-8") if path.exists() else ""
    rendered = replace_override(content, key, line)
    fd, temp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        # Windows has no os.fchmod; the local profile inherits its directory ACL.
        fchmod = getattr(os, "fchmod", None)
        if os.name != "nt" and fchmod is not None:
            fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(rendered)
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def upload_to_bitwarden(key: str, value: str) -> str:
    env = bw_cli.session_env()
    name = f"oooconf env: {key}"
    item: dict[str, object] = {
        "type": 2,
        "name": name,
        "secureNote": {"type": 0},
        "notes": value,
    }
    matches = [candidate for candidate in bw_cli.list_items(env=env, search=name) if candidate.get("name") == name]
    if matches:
        existing = matches[0]
        item_id: str | None = str(existing["id"])
        for keep_key in ("folderId", "organizationId", "favorite", "reprompt", "fields"):
            if keep_key in existing and existing[keep_key] is not None:
                item[keep_key] = existing[keep_key]
    else:
        item_id = None
    return str(bw_cli.save_item(item_id, item, env=env)["id"])


def prompt_missing(args: argparse.Namespace) -> tuple[str, str, bool]:
    if not sys.stdin.isatty():
        raise ValueError("KEY and VALUE are required outside an interactive terminal")
    key = args.key or input("Variable name: ").strip()
    value = args.value if args.value is not None else getpass.getpass("Variable value: ")
    upload = args.secrets
    if not upload:
        answer = input("Upload to Bitwarden secrets? [y/N]: ").strip().lower()
        upload = answer in {"y", "yes"}
    return key, value, upload


def main() -> int:
    argv = sys.argv[1:]
    if argv and argv[0] == "help":
        argv[0] = "--help"
    args = parser().parse_args(argv)
    cli_ui.enable_console_ui()
    try:
        key, value, upload = (
            prompt_missing(args) if args.key is None or args.value is None else (args.key, args.value, args.secrets)
        )
        if not KEY_RE.fullmatch(key):
            raise ValueError(f"invalid environment variable name: {key}")
        if "\n" in value or "\r" in value:
            raise ValueError("multiline environment variable values are not supported")

        local = Path(args.config_home).expanduser() / "ooodnakov" / "local"
        write_override(local / "env.zsh", key, f"export {key}={shlex.quote(value)}")
        write_override(local / "env.ps1", key, powershell_assignment(key, value))
        section_fancy("env", "Environment")
        key_label = colorize(key, "info", bold=True)
        status("ok", f"Updated {key_label} in {ui_path(local / 'env.zsh')} and {ui_path(local / 'env.ps1')}")
        if upload:
            item_id = upload_to_bitwarden(key, value)
            status("ok", f"Uploaded {key_label} to Bitwarden item {colorize(item_id, 'muted')}")
        return 0
    except (ValueError, OSError, bw_cli.BitwardenError) as exc:
        error("fail", f"oooconf env: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
