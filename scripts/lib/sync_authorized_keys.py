#!/usr/bin/env python3
"""Synchronize SSH authorized_keys from the optional private overlay repository.

Writes a managed marker block into the real authorized_keys file (never a symlink)
so machine-local or provider-injected keys outside the block are preserved and
OpenSSH StrictModes / Windows ACL requirements stay satisfied.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import contextlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

_SCRIPTS_DIR = Path(__file__).resolve().parents[1]
_CLI_DIR = _SCRIPTS_DIR / "cli"
_LIB_DIR = _SCRIPTS_DIR / "lib"
for _dir in (str(_CLI_DIR), str(_LIB_DIR)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

import cli_ui  # noqa: E402
from private_files import ensure_private_directory, write_private_atomic  # noqa: E402
from private_overlay import resolve_private_overlay_root  # noqa: E402

_DEFAULT_REPO_ROOT = Path(__file__).resolve().parents[2]
PRIVATE_AUTHORIZED_KEYS_RELATIVE = Path("ssh/authorized_keys")
WINDOWS_ADMIN_KEYS_RELATIVE = Path("ssh/administrators_authorized_keys")

MANAGED_BLOCK_START = "# --- oooconf:authorized_keys:start ---"
MANAGED_BLOCK_END = "# --- oooconf:authorized_keys:end ---"
MANAGED_HEADER_LINES = (
    "# Managed by oooconf from private overlay (ssh/authorized_keys).",
    "# Keys outside this block are preserved across syncs.",
)

# Locale-independent well-known Windows SIDs required by OpenSSH for
# C:\ProgramData\ssh\administrators_authorized_keys.
SID_SYSTEM = "*S-1-5-18"
SID_ADMINISTRATORS = "*S-1-5-32-544"

VALID_SSH_KEY_TYPES = frozenset(
    {
        "ssh-rsa",
        "ssh-dss",
        "ssh-ed25519",
        "ecdsa-sha2-nistp256",
        "ecdsa-sha2-nistp384",
        "ecdsa-sha2-nistp521",
        "sk-ssh-ed25519@openssh.com",
        "sk-ecdsa-sha2-nistp256@openssh.com",
        "ssh-rsa-cert-v01@openssh.com",
        "ssh-dss-cert-v01@openssh.com",
        "ssh-ed25519-cert-v01@openssh.com",
        "ecdsa-sha2-nistp256-cert-v01@openssh.com",
        "ecdsa-sha2-nistp384-cert-v01@openssh.com",
        "ecdsa-sha2-nistp521-cert-v01@openssh.com",
        "sk-ssh-ed25519-cert-v01@openssh.com",
        "sk-ecdsa-sha2-nistp256-cert-v01@openssh.com",
    }
)

TargetKind = Literal["user", "windows-admin"]
TargetStatus = Literal[
    "created",
    "updated",
    "unchanged",
    "dry-run",
    "skipped-elevation",
    "error",
]


@dataclass(frozen=True)
class TargetSpec:
    path: Path
    kind: TargetKind
    requires_elevation: bool = False


@dataclass(frozen=True)
class TargetResult:
    path: Path
    kind: TargetKind
    status: TargetStatus
    detail: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "path": str(self.path),
            "kind": self.kind,
            "status": self.status,
            "detail": self.detail,
        }


def _tokenize_authorized_key_line(line: str) -> list[str]:
    """Split an authorized_keys line on whitespace while respecting quoted option strings."""
    tokens: list[str] = []
    current: list[str] = []
    in_quotes = False
    escaped = False

    for ch in line:
        if escaped:
            current.append(ch)
            escaped = False
            continue
        if in_quotes:
            if ch == "\\":
                current.append(ch)
                escaped = True
            elif ch == '"':
                current.append(ch)
                in_quotes = False
            else:
                current.append(ch)
            continue
        if ch == '"':
            current.append(ch)
            in_quotes = True
        elif ch.isspace():
            if current:
                tokens.append("".join(current))
                current = []
        else:
            current.append(ch)

    if in_quotes:
        raise ValueError("unterminated quote in key options")
    if current:
        tokens.append("".join(current))
    return tokens


def _is_valid_base64_blob(blob: str) -> bool:
    if len(blob) < 16 or not blob.isascii():
        return False
    try:
        decoded = base64.b64decode(blob, validate=True)
    except (binascii.Error, ValueError):
        return False
    return len(decoded) >= 12


def validate_authorized_key_line(line: str) -> None:
    """Validate that a non-comment line is a well-formed OpenSSH authorized_keys entry."""
    tokens = _tokenize_authorized_key_line(line)
    if len(tokens) < 2:
        raise ValueError("expected '<key-type> <base64-key>'")

    if tokens[0] in VALID_SSH_KEY_TYPES:
        blob = tokens[1]
    elif len(tokens) >= 3 and tokens[1] in VALID_SSH_KEY_TYPES:
        blob = tokens[2]
    else:
        raise ValueError(f"unsupported or missing SSH key type: {tokens[0]!r}")

    if not _is_valid_base64_blob(blob):
        raise ValueError("invalid base64 SSH key payload")


def parse_authorized_keys_file(source: Path) -> list[str]:
    """Parse and validate public key entries from source, deduplicating while preserving order."""
    raw_text = source.read_text(encoding="utf-8")
    if raw_text.startswith("\ufeff"):
        raw_text = raw_text[1:]

    keys: list[str] = []
    seen: set[str] = set()
    for line_number, raw_line in enumerate(raw_text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            validate_authorized_key_line(line)
        except ValueError as exc:
            raise ValueError(f"{source}:{line_number}: {exc}") from exc
        if line not in seen:
            seen.add(line)
            keys.append(line)
    return keys


def render_managed_block(keys: list[str]) -> str:
    return "\n".join((MANAGED_BLOCK_START, *MANAGED_HEADER_LINES, *keys, MANAGED_BLOCK_END))


def merge_authorized_keys(existing: str | None, keys: list[str]) -> str:
    """Insert or replace the managed block while preserving all lines outside the markers."""
    block_lines = render_managed_block(keys).splitlines()
    if existing is None:
        return "\n".join(block_lines) + "\n"

    normalized = existing[1:] if existing.startswith("\ufeff") else existing
    normalized = normalized.replace("\r\n", "\n").replace("\r", "\n")
    if not normalized.strip():
        return "\n".join(block_lines) + "\n"

    lines = normalized.splitlines()
    start_indices = [idx for idx, line in enumerate(lines) if line == MANAGED_BLOCK_START]
    end_indices = [idx for idx, line in enumerate(lines) if line == MANAGED_BLOCK_END]

    if not start_indices and not end_indices:
        preserved = list(lines)
        while preserved and preserved[-1] == "":
            preserved.pop()
        merged_lines = [*preserved, "", *block_lines] if preserved else block_lines
        return "\n".join(merged_lines) + "\n"

    if len(start_indices) != 1 or len(end_indices) != 1 or end_indices[0] < start_indices[0]:
        raise ValueError("malformed oooconf authorized_keys markers in target file")

    start_idx = start_indices[0]
    end_idx = end_indices[0]
    merged_lines = [*lines[:start_idx], *block_lines, *lines[end_idx + 1 :]]
    return "\n".join(merged_lines) + "\n"


def resolve_authorized_keys_source(
    repo_root: Path | str,
    source_override: Path | str | None = None,
) -> Path | None:
    """Resolve the tracked authorized_keys file from an override or the optional private overlay."""
    if source_override is not None:
        return Path(source_override).expanduser().resolve()

    private_root = resolve_private_overlay_root(repo_root)
    if private_root is None:
        return None
    candidate = private_root / PRIVATE_AUTHORIZED_KEYS_RELATIVE
    if candidate.is_file():
        return candidate.resolve()
    return None


def detect_platform() -> str:
    if sys.platform == "win32":
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    return "linux"


def resolve_windows_programdata(programdata: Path | None = None) -> Path:
    if programdata is not None:
        return programdata
    raw = os.environ.get("PROGRAMDATA", "").strip()
    return Path(raw) if raw else Path(r"C:\ProgramData")


def resolve_targets(
    platform: str | None = None,
    home: Path | None = None,
    programdata: Path | None = None,
    include_windows_admin: bool = True,
) -> list[TargetSpec]:
    """Return authorized_keys target files for the current platform."""
    active_platform = platform or detect_platform()
    home_dir = (home or Path.home()).expanduser()
    targets = [
        TargetSpec(
            path=home_dir / ".ssh" / "authorized_keys",
            kind="user",
            requires_elevation=False,
        )
    ]

    if active_platform == "windows" and include_windows_admin:
        ssh_dir = resolve_windows_programdata(programdata) / "ssh"
        if ssh_dir.is_dir():
            targets.append(
                TargetSpec(
                    path=ssh_dir / "administrators_authorized_keys",
                    kind="windows-admin",
                    requires_elevation=True,
                )
            )
    return targets


def is_windows_admin() -> bool:
    if os.name != "nt":
        return False
    try:
        import ctypes

        windll = getattr(ctypes, "windll", None)
        if windll is None:
            return False
        return bool(windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def apply_windows_admin_acl(path: Path) -> None:
    """Restrict a Windows administrators_authorized_keys file to SYSTEM and Administrators only."""
    icacls = shutil.which("icacls")
    if not icacls:
        windir = Path(os.environ.get("WINDIR", r"C:\Windows"))
        icacls = str(windir / "System32" / "icacls.exe")

    proc = subprocess.run(
        [
            icacls,
            str(path),
            "/inheritance:r",
            "/grant:r",
            f"{SID_SYSTEM}:F",
            "/grant:r",
            f"{SID_ADMINISTRATORS}:F",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip() or f"exit code {proc.returncode}"
        raise OSError(f"icacls failed for {path}: {detail}")


def _write_windows_admin_atomic(
    path: Path,
    content: str,
    acl_setter: Callable[[Path], None],
) -> None:
    """Write UTF-8 LF content to a temp file, lock down its ACL, then atomically replace target."""
    fd, temp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(content)
        acl_setter(temp_path)
        os.replace(temp_name, path)
    finally:
        if temp_path.exists():
            with contextlib.suppress(OSError):
                temp_path.unlink()


def _ensure_posix_permissions(path: Path) -> None:
    if os.name == "nt":
        return
    ensure_private_directory(path.parent)
    if path.exists() and (path.stat().st_mode & 0o077) != 0:
        path.chmod(0o600)


def sync_target(
    spec: TargetSpec,
    keys: list[str],
    *,
    dry_run: bool = False,
    admin_check: Callable[[], bool] = is_windows_admin,
    acl_setter: Callable[[Path], None] = apply_windows_admin_acl,
) -> TargetResult:
    """Sync managed keys into one authorized_keys target file."""
    target = spec.path

    if spec.requires_elevation and not admin_check():
        return TargetResult(
            path=target,
            kind=spec.kind,
            status="skipped-elevation",
            detail="requires an elevated Administrator shell",
        )

    try:
        if target.is_symlink():
            return TargetResult(
                path=target,
                kind=spec.kind,
                status="error",
                detail="refusing to overwrite a symlinked authorized_keys file",
            )

        existed = target.exists()
        existing_text = target.read_text(encoding="utf-8") if existed else None
        merged = merge_authorized_keys(existing_text, keys)
    except PermissionError:
        if spec.requires_elevation:
            return TargetResult(
                path=target,
                kind=spec.kind,
                status="skipped-elevation",
                detail="requires an elevated Administrator shell",
            )
        return TargetResult(path=target, kind=spec.kind, status="error", detail="permission denied")
    except (OSError, ValueError) as exc:
        return TargetResult(path=target, kind=spec.kind, status="error", detail=str(exc))

    unchanged = existed and existing_text == merged

    if dry_run:
        action = "unchanged" if unchanged else ("would update" if existed else "would create")
        return TargetResult(path=target, kind=spec.kind, status="dry-run", detail=action)

    try:
        if spec.kind == "windows-admin":
            if unchanged:
                acl_setter(target)
                return TargetResult(path=target, kind=spec.kind, status="unchanged")
            _write_windows_admin_atomic(target, merged, acl_setter)
            return TargetResult(path=target, kind=spec.kind, status="updated" if existed else "created")

        ensure_private_directory(target.parent)
        if unchanged:
            _ensure_posix_permissions(target)
            return TargetResult(path=target, kind=spec.kind, status="unchanged")
        write_private_atomic(target, merged)
        return TargetResult(path=target, kind=spec.kind, status="updated" if existed else "created")
    except PermissionError:
        if spec.requires_elevation:
            return TargetResult(
                path=target,
                kind=spec.kind,
                status="skipped-elevation",
                detail="requires an elevated Administrator shell",
            )
        return TargetResult(path=target, kind=spec.kind, status="error", detail="permission denied")
    except OSError as exc:
        return TargetResult(path=target, kind=spec.kind, status="error", detail=str(exc))


def sync_authorized_keys(
    repo_root: Path | str,
    *,
    source_override: Path | str | None = None,
    platform: str | None = None,
    home: Path | None = None,
    programdata: Path | None = None,
    dry_run: bool = False,
    admin_check: Callable[[], bool] = is_windows_admin,
    acl_setter: Callable[[Path], None] = apply_windows_admin_acl,
) -> tuple[Path | None, list[str], list[TargetResult]]:
    """Resolve source and targets, then sync all applicable authorized_keys files."""
    source = resolve_authorized_keys_source(repo_root, source_override)
    if source is None:
        return None, [], []
    if not source.is_file():
        raise FileNotFoundError(f"authorized_keys source not found: {source}")

    keys = parse_authorized_keys_file(source)
    if not keys:
        return source, [], []

    targets = resolve_targets(platform=platform, home=home, programdata=programdata)
    results = [
        sync_target(
            spec,
            keys,
            dry_run=dry_run,
            admin_check=admin_check,
            acl_setter=acl_setter,
        )
        for spec in targets
    ]
    return source, keys, results


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Synchronize SSH authorized_keys from the optional private overlay repository.",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=_DEFAULT_REPO_ROOT,
        help="Main configuration repository root.",
    )
    parser.add_argument(
        "--source",
        type=Path,
        default=None,
        help="Override the authorized_keys source file path.",
    )
    parser.add_argument(
        "--platform",
        choices=("linux", "macos", "windows"),
        default=None,
        help="Override platform detection.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview changes without modifying authorized_keys files.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        source, keys, results = sync_authorized_keys(
            args.repo_root,
            source_override=args.source,
            platform=args.platform,
            dry_run=args.dry_run,
        )
    except (FileNotFoundError, ValueError, OSError) as exc:
        if args.json:
            print(json.dumps({"status": "error", "error": str(exc)}, indent=2))
        else:
            cli_ui.status("fail", f"authorized_keys sync failed: {exc}")
        return 1

    if source is None:
        if args.json:
            print(
                json.dumps({"status": "skipped", "reason": "no private ssh/authorized_keys", "targets": []}, indent=2)
            )
        return 0

    if not keys:
        if args.json:
            print(
                json.dumps(
                    {
                        "status": "skipped",
                        "source": str(source),
                        "reason": "no valid SSH public keys in source",
                        "targets": [],
                    },
                    indent=2,
                )
            )
        else:
            cli_ui.status(
                "warn",
                f"authorized_keys: skipped (no SSH public keys in {cli_ui.path(source, 'warn')})",
            )
        return 0

    has_error = any(item.status == "error" for item in results)
    if args.json:
        print(
            json.dumps(
                {
                    "status": "error" if has_error else "ok",
                    "source": str(source),
                    "key_count": len(keys),
                    "targets": [item.to_dict() for item in results],
                },
                indent=2,
            )
        )
        return 1 if has_error else 0

    elevation_skipped = False
    for item in results:
        if item.status in ("created", "updated", "unchanged"):
            cli_ui.status(
                "ok",
                f"authorized_keys ({item.status}, {len(keys)} key(s)): {cli_ui.path(item.path, 'ok')}",
            )
        elif item.status == "dry-run":
            cli_ui.status(
                "hint",
                f"[dry-run] authorized_keys ({item.detail}, {len(keys)} key(s)): {cli_ui.path(item.path, 'hint')}",
            )
        elif item.status == "skipped-elevation":
            elevation_skipped = True
            cli_ui.status(
                "warn",
                f"authorized_keys: skipped {cli_ui.path(item.path, 'warn')} ({item.detail})",
            )
        else:
            cli_ui.status(
                "fail",
                f"authorized_keys: failed {cli_ui.path(item.path, 'fail')} ({item.detail})",
            )

    if elevation_skipped:
        cli_ui.status(
            "hint",
            "Re-run 'oooconf update --no-deps' (or sync_authorized_keys.py) from an elevated Administrator PowerShell to update administrators_authorized_keys.",
        )

    return 1 if has_error else 0


if __name__ == "__main__":
    sys.exit(main())
