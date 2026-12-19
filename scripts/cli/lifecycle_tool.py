#!/usr/bin/env python3
"""Structured diagnostics and portable snapshot support for oooconf."""

from __future__ import annotations

import argparse
import functools
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from scripts.cli.cli_ui import colorize, icon, status  # noqa: E402
from scripts.cli.cli_ui import path as ui_path  # noqa: E402
from scripts.cli.env_tool import write_override  # noqa: E402
from scripts.cli.operation_plan import build_plan, selected_links  # noqa: E402
from scripts.cli.profile_manager import ProfileError, resolve_profile  # noqa: E402
from scripts.cli.read_optional_deps import load_deps, normalized_deps  # noqa: E402
from scripts.cli.transaction_apply import INCOMPLETE_STATUSES, _load_journals, apply  # noqa: E402
from scripts.link_manager import get_platform  # noqa: E402

DIAGNOSTIC_SCHEMA_VERSION = 1
SNAPSHOT_VERSION = 1
GENERATED_FILES = (
    "home/.config/ooodnakov/completions/oooconf-completions.ps1",
    "home/.config/ooodnakov/zsh/completions/_oooconf",
    "scripts/cli/oooconf-commands.txt",
)
PREFERENCES = {
    "theme": ("OOOCONF_THEME", {"default", "catppuccin", "gruvbox", "nord", "tokyonight", "noctalia"}),
    "color_mode": ("OOOCONF_COLOR_MODE", {"dark", "light"}),
    "prompt": ("OOOCONF_ZSH_PROMPT", {"p10k", "ohmyposh"}),
    "prompt_style": ("OOOCONF_PROMPT_STYLE", {"verbose", "concise"}),
    "forgit_aliases": ("OOODNAKOV_FORGIT_ALIAS_MODE", {"plain", "forgit"}),
    "typo_handling": ("OOODNAKOV_TYPO_HANDLING_MODE", {"silent", "suggest", "help"}),
    "psfzf_tab": ("OOODNAKOV_PSFZF_TAB", {"enabled", "disabled"}),
    "psfzf_git": ("OOODNAKOV_PSFZF_GIT", {"enabled", "disabled"}),
    "auto_uv_env": ("OOODNAKOV_AUTO_UV_ENV_MODE", {"disabled", "existing", "enabled", "quiet"}),
    "window_manager": ("OOODNAKOV_DEFAULT_WM", {"komorebi", "glazewm", "aerospace", "omniwm"}),
    "bar": ("OOODNAKOV_DEFAULT_BAR", {"zebar", "yabs", "sketchybar"}),
}


class LifecycleError(ValueError):
    """Raised for an invalid diagnostic or snapshot request."""


@dataclass(frozen=True)
class Check:
    id: str
    status: str
    severity: str
    message: str
    remediation: str | None = None


_WINDOWS_DRIVE_MOUNT = re.compile(r"^/mnt/[A-Za-z]/")
_WIN_DEFAULT_PATHEXT = getattr(shutil, "_WIN_DEFAULT_PATHEXT", ".COM;.EXE;.BAT;.CMD;.VBS;.JS;.WS;.MSC")


class _PathIndex:
    """Single-pass PATH index that keeps shutil.which resolution semantics.

    Each PATH directory is scanned once, so a diagnostics run resolves many
    binaries without walking the whole PATH for every one of them.
    """

    __slots__ = ("_entries", "_resolved")

    def __init__(self) -> None:
        raw = os.environ.get("PATH")
        if raw is None:
            confstr = getattr(os, "confstr", None)
            if confstr is not None:
                try:
                    raw = confstr("CS_PATH")
                except ValueError:
                    raw = os.defpath
            else:
                raw = os.defpath
        entries = raw.split(os.pathsep) if raw else []
        if entries and sys.platform == "win32" and not os.environ.get("NODEFAULTCURRENTDIRECTORYINEXEPATH"):
            entries.insert(0, os.curdir)
        scanned: list[tuple[str, frozenset[str]]] = []
        for entry in entries:
            try:
                with os.scandir(entry or os.curdir) as iterator:
                    names = frozenset(item.name.casefold() for item in iterator)
            except OSError:
                names = frozenset()
            scanned.append((entry, names))
        self._entries = tuple(scanned)
        self._resolved: dict[str, str | None] = {}

    def which(self, binary: str) -> str | None:
        if binary not in self._resolved:
            self._resolved[binary] = self._resolve(binary)
        return self._resolved[binary]

    def _resolve(self, binary: str) -> str | None:
        if os.sep in binary or (os.altsep and os.altsep in binary):
            return shutil.which(binary)
        wanted = {binary.casefold()}
        if sys.platform == "win32":
            pathext = os.environ.get("PATHEXT") or _WIN_DEFAULT_PATHEXT
            for extension in pathext.split(os.pathsep):
                if extension:
                    wanted.add((binary + extension.rstrip(".")).casefold())
        candidates = [entry for entry, names in self._entries if names & wanted]
        if not candidates:
            return None
        search_path = os.pathsep.join(candidates) or os.pathsep
        return shutil.which(binary, path=search_path)


@functools.lru_cache(maxsize=1)
def _is_wsl() -> bool:
    """Detect WSL, where Windows host binaries leak onto PATH."""
    if os.environ.get("WSL_DISTRO_NAME") or os.environ.get("WSL_INTEROP"):
        return True
    try:
        version = Path("/proc/version").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    version = version.lower()
    return "microsoft" in version or "wsl" in version


def _resolve_binary(binary: str, index: _PathIndex | None) -> str | None:
    return shutil.which(binary) if index is None else index.which(binary)


def _windows_host_binary(dependency: dict[str, object], index: _PathIndex | None = None) -> str | None:
    """Return the resolved path when a tool only exists as a Windows host binary.

    Inside WSL, host executables appear on PATH as /mnt/<drive>/... paths. They
    are not installed in the distro and must not count as available.
    """
    if not _is_wsl():
        return None
    binary = dependency.get("bin") or dependency.get("key")
    if not isinstance(binary, str):
        return None
    resolved = _resolve_binary(binary, index)
    if resolved and _WINDOWS_DRIVE_MOUNT.match(resolved):
        return resolved
    return None


def _dependency_available(dependency: dict[str, object], index: _PathIndex | None = None) -> bool:
    binary = dependency.get("bin") or dependency.get("key")
    if not isinstance(binary, str) or _resolve_binary(binary, index) is None:
        return False
    return _windows_host_binary(dependency, index) is None


def _generated_drift(repo_root: Path) -> bool:
    if not (repo_root / ".git").exists():
        return False
    result = subprocess.run(["git", "diff", "--quiet", "--", *GENERATED_FILES], cwd=repo_root, check=False)
    return result.returncode != 0


def diagnostics(repo_root: Path, platform: str, profile_name: str | None, mode: str) -> dict[str, Any]:
    """Return a stable, secret-free diagnostic document."""
    repo_root = repo_root.resolve()
    profile = resolve_profile(repo_root, platform, profile_name)
    index = _PathIndex()
    checks: list[Check] = []
    checks.append(
        Check(
            "profile.selection",
            "pass" if profile else "warning",
            "info" if profile else "warning",
            f"Profile {profile.name} is valid." if profile else "No portable profile is selected.",
            None if profile else "Pass --profile NAME or create local/profile.toml.",
        )
    )
    links = selected_links(repo_root, platform, profile.name if profile else None, profile.links if profile else None)
    healthy = 0
    for source, target, _key in links:
        if target.is_symlink() and target.resolve(strict=False) == source.resolve(strict=False):
            healthy += 1
    checks.append(
        Check(
            "links.managed",
            "pass" if healthy == len(links) else "error",
            "info" if healthy == len(links) else "error",
            f"{healthy} of {len(links)} managed links are correct.",
            None if healthy == len(links) else "Run oooconf apply to repair managed links.",
        )
    )
    records = {str(item["key"]): item for item in normalized_deps(platform)}
    dependencies = profile.dependencies if profile else tuple(records)
    available = sum(_dependency_available(records[key], index) for key in dependencies if key in records)
    checks.append(
        Check(
            "dependencies.available",
            "pass" if available == len(dependencies) else "warning",
            "info" if available == len(dependencies) else "warning",
            f"{available} of {len(dependencies)} recommended dependencies are available.",
            None if available == len(dependencies) else "Run oooconf deps with the missing dependency keys.",
        )
    )
    host_binaries: list[str] = []
    for key in dependencies:
        record = records.get(key)
        if record is None:
            continue
        resolved = _windows_host_binary(record, index)
        if resolved:
            host_binaries.append(f"{key} -> {resolved}")
    if host_binaries:
        listed = ", ".join(host_binaries[:5])
        if len(host_binaries) > 5:
            listed += f", +{len(host_binaries) - 5} more"
        host_message = f"Resolved from Windows host binaries instead of WSL installs: {listed}"
    else:
        host_message = "No dependency resolves to a Windows host binary."
    checks.append(
        Check(
            "dependencies.native",
            "warning" if host_binaries else "pass",
            "warning" if host_binaries else "info",
            host_message,
            "Run oooconf deps <key> to install native copies inside WSL." if host_binaries else None,
        )
    )
    if platform == "linux":
        toolset = load_deps()["linux"]
        for requirement, status, severity in (("required", "error", "error"), ("suggested", "warning", "warning")):
            keys = [key for key in toolset.get(requirement, []) if key in records]
            missing = [key for key in keys if not _dependency_available(records[key], index)]
            if missing:
                remediation = f"Run oooconf deps {' '.join(missing)} to install them."
                if "docker" in missing:
                    remediation = (
                        f"Run oooconf deps {' '.join(missing)} to install them on Linux "
                        "(Docker Engine uses the official distro procedure). "
                        "macOS/Windows and manual fallbacks: docs/docker-install.md."
                    )
                checks.append(
                    Check(
                        f"dependencies.{requirement}",
                        status,
                        severity,
                        f"Missing {requirement} Linux tools: {', '.join(missing)}.",
                        remediation,
                    )
                )
            else:
                checks.append(
                    Check(
                        f"dependencies.{requirement}",
                        "pass",
                        "info",
                        f"All {requirement} Linux tools are installed: {', '.join(keys) or 'none'}.",
                        None,
                    )
                )
    incomplete = sum(data.get("status") in INCOMPLETE_STATUSES for _path, data in _load_journals())
    checks.append(
        Check(
            "transactions.incomplete",
            "pass" if not incomplete else "error",
            "info" if not incomplete else "error",
            f"{incomplete} incomplete transaction(s) found.",
            None if not incomplete else "Run oooconf rollback --last, then inspect the transaction journal.",
        )
    )
    drift = _generated_drift(repo_root)
    checks.append(
        Check(
            "generated.drift",
            "warning" if drift else "pass",
            "warning" if drift else "info",
            "Generated artifacts differ from the checkout." if drift else "Generated artifacts have no tracked drift.",
            "Run oooconf completions and oooconf lock, then review the diff." if drift else None,
        )
    )
    counts = {status: sum(check.status == status for check in checks) for status in ("pass", "warning", "error")}
    return {
        "schema_version": DIAGNOSTIC_SCHEMA_VERSION,
        "command": mode,
        "platform": platform,
        "profile": profile.name if profile else None,
        "capabilities": list(profile.capabilities) if profile else [],
        "skipped_capabilities": list(profile.skipped_capabilities) if profile else [],
        "managed_links": {"total": len(links), "healthy": healthy},
        "dependencies": {"recommended": len(dependencies), "available": available},
        "incomplete_transactions": incomplete,
        "generated_artifact_drift": drift,
        "summary": counts,
        "checks": [asdict(check) for check in checks],
    }


def render_diagnostics(document: dict[str, Any], output_format: str) -> str:
    if output_format == "json":
        return json.dumps(document, indent=2, sort_keys=True)
    role_by_status = {"pass": "ok", "warning": "warn", "error": "fail", "skipped": "hint"}
    lines = [f"oooconf {document['command']} ({document['platform']}, schema v{document['schema_version']})"]
    for item in document["checks"]:
        role = role_by_status.get(str(item["status"]), "info")
        lines.append(f"{colorize(icon(role), role, bold=True)} {item['id']}: {item['message']}")
        if item["remediation"]:
            lines.append(f"  {colorize(icon('hint'), 'hint')} remediation: {item['remediation']}")
    summary = document["summary"]
    lines.append(f"Summary: {summary['pass']} passed, {summary['warning']} warning(s), {summary['error']} error(s)")
    return "\n".join(lines)


def _safe_preferences() -> dict[str, str]:
    result = {}
    for name, (variable, allowed) in PREFERENCES.items():
        value = os.environ.get(variable)
        if value in allowed:
            result[name] = value
    return result


def _snapshot_document(repo_root: Path, platform: str, profile_name: str | None) -> dict[str, Any]:
    profile = resolve_profile(repo_root, platform, profile_name)
    if profile is None:
        raise LifecycleError("snapshot export requires --profile or a machine-local default profile")
    return {
        "version": SNAPSHOT_VERSION,
        "profile": profile.name,
        "capabilities": list(profile.capabilities),
        "preferences": _safe_preferences(),
    }


def _toml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def render_snapshot(document: dict[str, Any]) -> str:
    capabilities = document["capabilities"]
    preferences = document["preferences"]
    lines = [
        f"version = {SNAPSHOT_VERSION}",
        f"profile = {_toml_string(str(document['profile']))}",
        "capabilities = [" + ", ".join(_toml_string(str(item)) for item in capabilities) + "]",
        "",
        "[preferences]",
    ]
    lines.extend(f"{key} = {_toml_string(str(preferences[key]))}" for key in sorted(preferences))
    return "\n".join(lines) + "\n"


def _atomic_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        fchmod = getattr(os, "fchmod", None)
        if os.name != "nt" and fchmod is not None:
            fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(content)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def load_snapshot(path: Path, repo_root: Path, platform: str) -> dict[str, Any]:
    try:
        with path.open("rb") as stream:
            document = tomllib.load(stream)
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise LifecycleError(f"Unable to read snapshot: {error}") from error
    if (
        set(document) != {"version", "profile", "capabilities", "preferences"}
        or document.get("version") != SNAPSHOT_VERSION
    ):
        raise LifecycleError("snapshot must contain only version 1, profile, capabilities, and preferences")
    profile_name = document.get("profile")
    capabilities = document.get("capabilities")
    preferences = document.get("preferences")
    if not isinstance(profile_name, str) or not profile_name:
        raise LifecycleError("snapshot profile must be a non-empty string")
    profile = resolve_profile(repo_root, platform, profile_name)
    if profile is None or not isinstance(capabilities, list) or capabilities != list(profile.capabilities):
        raise LifecycleError("snapshot capabilities do not match the declared profile")
    if not isinstance(preferences, dict) or set(preferences) - PREFERENCES.keys():
        raise LifecycleError("snapshot contains an unknown preference")
    for key, value in preferences.items():
        if not isinstance(value, str) or value not in PREFERENCES[key][1]:
            raise LifecycleError(f"snapshot preference {key} has an unsupported value")
    return document


def snapshot_preview(document: dict[str, Any], repo_root: Path, platform: str) -> dict[str, Any]:
    plan = build_plan(repo_root, platform, scope="links", profile_name=str(document["profile"]))
    operations = plan["operations"]
    assert isinstance(operations, list)
    return {
        "schema_version": SNAPSHOT_VERSION,
        "valid": True,
        "profile": document["profile"],
        "capabilities": document["capabilities"],
        "preferences": document["preferences"],
        "planned_operations": len(operations),
    }


def apply_snapshot(document: dict[str, Any], repo_root: Path, platform: str) -> int:
    profile_name = str(document["profile"])
    build_plan(repo_root, platform, scope="links", profile_name=profile_name)
    _path, status = apply(repo_root, platform, profile_name)
    if status:
        return status
    config_home = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    local = config_home / "ooodnakov/local"
    for key, value in document["preferences"].items():
        variable = PREFERENCES[key][0]
        write_override(local / "env.zsh", variable, f"export {variable}={shlex.quote(value)}")
        write_override(local / "env.ps1", variable, f"$env:{variable} = '{value}'")
    _atomic_text(repo_root / "home/.config/ooodnakov/local/profile.toml", f"profile = {_toml_string(profile_name)}\n")
    return 0


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description=__doc__)
    result.add_argument("--repo-root", type=Path, default=REPO_ROOT)
    result.add_argument("--platform", choices=("linux", "macos", "windows"), default=None)
    result.add_argument("--profile")
    commands = result.add_subparsers(dest="command", required=True)
    for command in ("doctor", "status"):
        child = commands.add_parser(command)
        child.add_argument("--format", choices=("text", "json"), default="text")
        child.add_argument("--platform", choices=("linux", "macos", "windows"), default=None)
    snapshot = commands.add_parser("snapshot")
    snapshot.add_argument("--platform", choices=("linux", "macos", "windows"), default=None)
    snapshot_commands = snapshot.add_subparsers(dest="snapshot_command", required=True)
    export = snapshot_commands.add_parser("export")
    export.add_argument("--output", "-o", type=Path, required=True)
    for command in ("inspect", "apply"):
        child = snapshot_commands.add_parser(command)
        child.add_argument("file", type=Path)
        if command == "inspect":
            child.add_argument("--format", choices=("text", "json"), default="text")
    return result


def cli(argv: list[str] | None = None) -> int:
    argument_parser = parser()
    args = argument_parser.parse_args(argv)
    platform = args.platform or get_platform()
    try:
        if args.command in {"doctor", "status"}:
            document = diagnostics(args.repo_root, platform, args.profile, args.command)
            print(render_diagnostics(document, args.format))
            return 1 if args.command == "doctor" and document["summary"]["error"] else 0
        if args.snapshot_command == "export":
            document = _snapshot_document(args.repo_root, platform, args.profile)
            _atomic_text(args.output, render_snapshot(document))
            status("ok", f"Exported portable snapshot to {ui_path(args.output)}")
            return 0
        document = load_snapshot(args.file, args.repo_root, platform)
        if args.snapshot_command == "inspect":
            preview = snapshot_preview(document, args.repo_root, platform)
            if args.format == "json":
                print(json.dumps(preview, indent=2, sort_keys=True))
            else:
                status("ok", f"Valid snapshot for profile {preview['profile']}.")
                status("hint", f"Capabilities: {', '.join(preview['capabilities'])}")
                status(
                    "hint",
                    f"Preferences: {len(preview['preferences'])}; planned operations: {preview['planned_operations']}",
                )
            return 0
        return apply_snapshot(document, args.repo_root, platform)
    except (LifecycleError, ProfileError, OSError, RuntimeError) as error:
        argument_parser.error(str(error))
    return 2


if __name__ == "__main__":
    raise SystemExit(cli())
