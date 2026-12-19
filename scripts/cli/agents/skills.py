from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from .config import (
    expand_overlay_vars,
    load_common_data,
    parse_agent_clis,
    prompt_yes_no,
    read_json,
    resolve_private_root,
    write_common_data,
)
from .models import (
    interactive_select,
    is_interactive,
    print_error_line,
    print_section,
    print_spacer,
    print_status_line,
    resolve_collab,
)

# Agent skills directories for repo-local skills (`installer = "local"`).
LOCAL_SKILL_DIRS: dict[str, tuple[str, str]] = {
    "omp": ("omp", "~/.omp/agent/skills"),
    "claude": ("claude", "~/.claude/skills"),
    "codex": ("codex", "~/.codex/skills"),
    "antigravity": ("agy", "~/.gemini/config/skills"),
    "pi": ("pi", "~/.pi/agent/skills"),
    "opencode": ("opencode", "~/.config/opencode/skills"),
    "agents": ("", "~/.agents/skills"),
}

_DEFAULT_LOCAL_SKILL_AGENTS: tuple[str, ...] = ("omp", "claude", "codex", "antigravity")
_IGNORED_SKILL_ENTRIES: frozenset[str] = frozenset({".system", "codex-primary-runtime"})

# Mapping from agent CLI executable name to ``skills`` CLI ``-a`` target name.
SKILLS_CLI_AGENT_MAP: dict[str, str] = {
    "claude": "claude-code",
    "codex": "codex",
    "agy": "antigravity",
    "pi": "pi",
    "opencode": "opencode",
    "cursor-agent": "cursor",
    "command-code": "command-code",
    "qwen": "qwen-code",
}


def windows_launcher(name: str, which: Any = None) -> str:
    """Return ``name`` resolved to a path Windows can actually launch.

    ``shutil.which`` returns the extensionless POSIX shim first on Windows
    (pnpm ships one) and ``CreateProcess`` cannot run it, so prefer a PATHEXT
    variant. Returns ``name`` unchanged when no such variant exists or on
    non-Windows platforms.
    """
    if os.name != "nt":
        return name
    finder = which or shutil.which
    extensions = [ext.strip() for ext in os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(";") if ext.strip()]
    lowered = {ext.lower() for ext in extensions}
    found = finder(name)
    if found and Path(found).suffix.lower() in lowered:
        return found
    for ext in extensions:
        candidate = finder(name + ext)
        if candidate:
            return candidate
    return name


def canonicalize_skill_source(source: str) -> str:
    """Normalize a skill repository specifier to a canonical URL."""
    src = source.strip()
    if src.startswith("https://github.com/"):
        src = src.rstrip("/")
        if src.endswith(".git"):
            src = src[:-4]
        return src
    if "://" in src:
        return src.rstrip("/")
    return f"https://github.com/{src.rstrip('/')}"


def _normalize_skill_agent(agent: str) -> str:
    key = agent.strip().lower()
    if key == "agy":
        return "antigravity"
    if key == "claude-code":
        return "claude"
    return key


def resolve_skill_source(repo_root: Path, raw_source: str, private_root: Path | None = None) -> Path:
    """Resolve a local skill source path (repo-relative, ``~``, absolute, or ``{PRIVATE_ROOT}``)."""
    expanded = expand_overlay_vars(raw_source.strip(), repo_root, private_root=private_root)
    candidate = Path(expanded)
    return candidate if candidate.is_absolute() else (repo_root / candidate)


def discover_hub_skill_specs(
    repo_root: Path,
    hubs: list[dict[str, Any]],
    explicit_specs: list[dict[str, Any]],
    private_root: Path | None = None,
) -> list[dict[str, Any]]:
    """Expand configured ``skill_hubs`` directories into synthetic local skill specs."""
    seen: set[str] = {
        str(spec.get("name", ""))
        for spec in explicit_specs
        if isinstance(spec, dict)
        and str(spec.get("installer", "")).lower() == "local"
        and str(spec.get("name", "")).strip()
    }
    discovered: list[dict[str, Any]] = []
    for hub in hubs:
        if not isinstance(hub, dict) or hub.get("enabled") is False:
            continue
        raw_dir = str(hub.get("source_dir", "")).strip()
        if not raw_dir:
            continue
        hub_dir = resolve_skill_source(repo_root, raw_dir, private_root=private_root)
        if not hub_dir.is_dir():
            continue
        exclude = {str(name) for name in (hub.get("exclude") or [])} | set(_IGNORED_SKILL_ENTRIES)
        for child in sorted(hub_dir.iterdir(), key=lambda p: p.name.lower()):
            if child.name.startswith(".") or child.name in exclude or child.name in seen:
                continue
            if not child.is_dir() or not (child / "SKILL.md").is_file():
                continue
            spec: dict[str, Any] = {
                "name": child.name,
                "installer": "local",
                "source": str(child),
            }
            if hub.get("agents"):
                spec["agents"] = list(hub["agents"])
            if hub.get("exclude_agents"):
                spec["exclude_agents"] = list(hub["exclude_agents"])
            discovered.append(spec)
            seen.add(child.name)
    return discovered


def local_skill_links(
    repo_root: Path, spec: dict[str, Any], wanted: set[str] | None = None
) -> list[tuple[str, Path, Path]]:
    """Return ``(agent, source dir, target link)`` for a local skill spec, for installed agents."""
    skill_dirs = resolve_collab("LOCAL_SKILL_DIRS", LOCAL_SKILL_DIRS)
    shutil_mod = resolve_collab("shutil", shutil)
    private_root = resolve_collab("resolve_private_root", resolve_private_root)(repo_root)
    source = resolve_skill_source(repo_root, str(spec.get("source", "")), private_root=private_root)
    name = str(spec.get("name", ""))
    raw_agents = spec.get("agents")
    if raw_agents:
        agents = [_normalize_skill_agent(str(agent)) for agent in raw_agents]
    else:
        agents = [
            agent for agent in skill_dirs if agent in _DEFAULT_LOCAL_SKILL_AGENTS or agent not in LOCAL_SKILL_DIRS
        ]
    excluded = {_normalize_skill_agent(str(agent)) for agent in (spec.get("exclude_agents") or ())}
    wanted_norm = {_normalize_skill_agent(agent) for agent in wanted} if wanted else None
    links: list[tuple[str, Path, Path]] = []
    for agent in agents:
        if agent in excluded:
            continue
        if wanted_norm and agent not in wanted_norm:
            continue
        entry = skill_dirs.get(agent)
        if not entry:
            continue
        if entry[0] and not shutil_mod.which(entry[0]):
            continue
        target = Path(entry[1]).expanduser() / name
        if source.exists() and target.parent.exists():
            try:
                if target.parent.resolve() == source.parent.resolve() and target.name == source.name:
                    continue
            except OSError:
                pass
        links.append((agent, source, target))
    return links


def sync_local_skills(
    repo_root: Path,
    specs: list[dict[str, Any]],
    check_only: bool,
    dry_run: bool,
    wanted: set[str] | None = None,
) -> tuple[int, int, int]:
    """Link repo-local and hub skill folders into each agent's skills directory."""
    private_root = resolve_collab("resolve_private_root", resolve_private_root)(repo_root)
    attempted = skipped = failed = 0
    for spec in specs:
        name = str(spec.get("name", "unknown"))
        source = resolve_skill_source(repo_root, str(spec.get("source", "")), private_root=private_root)
        if not source.is_dir():
            print_status_line("fail", f"Local skill source missing: {source}")
            failed += 1
            continue
        links = local_skill_links(repo_root, spec, wanted)
        if not links:
            print_status_line("missing", f"{name}: no configured agent CLI found; skipping.")
            skipped += 1
            continue
        for agent, src, target in links:
            attempted += 1
            if target.is_symlink():
                if not target.exists():
                    if check_only or dry_run:
                        print_status_line("ok", f"Plan: fix broken link {name} in {agent} ({target})")
                        continue
                    try:
                        target.unlink()
                        target.symlink_to(src, target_is_directory=True)
                    except OSError as error:
                        print_status_line("fail", f"{name}: cannot replace broken link {target}: {error}")
                        failed += 1
                        continue
                    print_status_line("ok", f"{name}: fixed broken link in {agent} ({target})")
                    continue
                if target.resolve() == src.resolve():
                    print_status_line("ok", f"{name}: {agent} up to date ({target})")
                else:
                    print_status_line("warn", f"{name}: {target} points elsewhere; leaving it")
                    skipped += 1
                continue
            if target.exists():
                print_status_line("warn", f"{name}: {target} exists and is not a managed link; leaving it")
                skipped += 1
                continue
            if check_only or dry_run:
                print_status_line("ok", f"Plan: link {name} into {agent} ({target})")
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                target.symlink_to(src, target_is_directory=True)
            except OSError as error:
                print_status_line("fail", f"{name}: cannot link {target}: {error}")
                failed += 1
                continue
            print_status_line("ok", f"{name}: linked into {agent} ({target})")
    return attempted, skipped, failed


def skills_cli_agent_targets(config: dict[str, Any], wanted: set[str] | None = None) -> list[str]:
    """Return ``skills`` CLI ``-a`` target names for installed agent CLIs."""
    shutil_mod = resolve_collab("shutil", shutil)
    targets: list[str] = []
    for cli in parse_agent_clis(config["agent_clis"]):
        mapped = SKILLS_CLI_AGENT_MAP.get(cli.command)
        if not mapped or mapped in targets:
            continue
        if wanted is not None and cli.command.lower() not in wanted and mapped.lower() not in wanted:
            continue
        if shutil_mod.which(cli.command):
            targets.append(mapped)
    return targets


def build_skills_cli_command(
    spec: dict[str, Any],
    config: dict[str, Any],
    targets: list[str] | None = None,
) -> list[str]:
    """Build the ``pnpm dlx skills add`` command for a skill spec."""
    command = [
        "pnpm",
        "dlx",
        "skills",
        "add",
        str(spec["source"]),
        "--skill",
        str(spec["name"]),
        "-g",
        "-y",
    ]
    resolved_targets = skills_cli_agent_targets(config) if targets is None else targets
    for target in resolved_targets:
        command.extend(["-a", target])
    return command


def cmd_skills_sync(
    repo_root: Path,
    config: dict[str, Any],
    check_only: bool,
    agents: list[str] | None = None,
    dry_run: bool = False,
    select: bool = False,
    local_only: bool = False,
) -> int:
    """Synchronize configured ``skill_specs`` and ``skill_hubs`` across agent ecosystems."""
    common_data = resolve_collab("load_common_data", load_common_data)(repo_root, config, include_local=True)
    skill_specs = common_data.get("skill_specs", [])
    skill_hubs = common_data.get("skill_hubs", [])
    private_root = resolve_collab("resolve_private_root", resolve_private_root)(repo_root)
    hub_specs = discover_hub_skill_specs(repo_root, skill_hubs, skill_specs, private_root=private_root)
    if not skill_specs and not hub_specs:
        print_error_line("fail", "No skill_specs or skill_hubs configured.")
        return 0

    local_specs = [s for s in skill_specs if str(s.get("installer", "")).lower() == "local"] + hub_specs
    cli_specs = [] if local_only else [s for s in skill_specs if str(s.get("installer", "")).lower() == "skills"]
    unknown_specs = [s for s in skill_specs if str(s.get("installer", "")).lower() not in {"local", "skills"}]

    skill_dirs = resolve_collab("LOCAL_SKILL_DIRS", LOCAL_SKILL_DIRS)
    default_local_agents = [agent for agent in skill_dirs if agent != "agents"]
    local_agent_keys = {
        _normalize_skill_agent(str(agent))
        for spec in local_specs
        for agent in (spec.get("agents") or default_local_agents)
    }
    cli_agent_canonical = (
        {("antigravity" if cmd == "agy" else cmd) for cmd in SKILLS_CLI_AGENT_MAP} if cli_specs else set()
    )
    cli_agent_aliases = (
        {cmd.lower() for cmd in SKILLS_CLI_AGENT_MAP} | {target.lower() for target in SKILLS_CLI_AGENT_MAP.values()}
        if cli_specs
        else set()
    )
    select_agents = sorted(local_agent_keys | cli_agent_canonical)
    known_agents = local_agent_keys | cli_agent_aliases
    if select and agents is not None:
        print_status_line("fail", "--select cannot be combined with --agents.")
        return 1
    if select:
        if not resolve_collab("is_interactive", is_interactive)():
            print_status_line("fail", "--select requires an interactive terminal.")
            return 1
        agents = resolve_collab("interactive_select", interactive_select)(
            select_agents, title="Select agents to sync skills for"
        )
        if agents is None:
            print_status_line("info", "Cancelled.")
            return 1
        if not agents:
            print_status_line("info", "No agents selected.")
            return 0

    wanted: set[str] = set()
    if agents:
        wanted = {agent.lower() for agent in agents}
        if "agy" in wanted:
            wanted.add("antigravity")
        if "antigravity" in wanted:
            wanted.add("agy")
        unmatched = sorted({agent.lower() for agent in agents} - known_agents)
        for agent in unmatched:
            print_status_line("warn", f"No skill specs configured for agent '{agent}'.")
        matched_agents = wanted & known_agents
        if not matched_agents or (not cli_specs and not local_specs):
            print_status_line("warn", f"No skill specs match agents: {', '.join(agents)}")
            return 1

    print_section("Agent Skills Sync (dry-run)" if dry_run else "Agent Skills Sync")
    print_status_line("hint", f"Mode: {'dry-run' if dry_run else 'check' if check_only else 'sync'}")
    if agents:
        print_status_line("hint", f"Agents: {', '.join(agents)}")

    shutil_mod = resolve_collab("shutil", shutil)
    subprocess_mod = resolve_collab("subprocess", subprocess)

    attempted = 0
    failed = 0
    skipped = 0
    synced = 0

    for spec in unknown_specs:
        attempted += 1
        failed += 1
        print_status_line(
            "fail",
            f"Unsupported skill spec '{spec.get('name', 'unknown')}': set installer to 'skills' or 'local'.",
        )

    filtered_cli_targets = skills_cli_agent_targets(config, wanted) if agents else None
    for spec in cli_specs:
        name = str(spec.get("name", "unknown"))
        source = str(spec.get("source", "")).strip()
        if not source:
            print_status_line("fail", f"Invalid skill spec: {name} (missing source)")
            failed += 1
            continue

        if agents and not filtered_cli_targets:
            print_status_line("missing", f"{name}: no matching installed skills CLI agent; skipping.")
            skipped += 1
            continue

        attempted += 1
        if not shutil_mod.which("pnpm"):
            print_status_line("missing", f"pnpm not found; skipping skill {name}.")
            skipped += 1
            continue

        command = build_skills_cli_command(spec, config, targets=filtered_cli_targets)
        command_display = shlex.join(command)
        if check_only or dry_run:
            print_status_line("ok", f"Plan: {name} via skills CLI")
            print_status_line("hint", f"  command: {command_display}")
            continue

        print_status_line("ok", f"Syncing {name} via skills CLI...")
        print_status_line("hint", f"  command: {command_display}")
        sys.stdout.flush()
        command[0] = windows_launcher(command[0], shutil_mod.which)
        try:
            subprocess_mod.run(command, check=True)
            print_status_line("ok", f"Successfully synced {name}")
            synced += 1
        except subprocess.CalledProcessError as exc:
            print_status_line("fail", f"Failed to sync {name}: {exc}")
            failed += 1
        except OSError as exc:
            print_status_line(
                "missing",
                f"Cannot execute '{command[0]}' ({exc}); skipping skill {name}.",
            )
            skipped += 1

    if local_specs:
        sync_local_fn = resolve_collab("sync_local_skills", sync_local_skills)
        local_attempted, local_skipped, local_failed = sync_local_fn(
            repo_root, local_specs, check_only, dry_run, wanted if agents else None
        )
        attempted += local_attempted
        skipped += local_skipped
        failed += local_failed
        if not check_only and not dry_run:
            synced += max(0, local_attempted - local_skipped - local_failed)

    print_spacer()
    print_status_line("info", f"Summary: synced {synced}/{attempted} attempted; skipped {skipped}; failed {failed}.")
    return 1 if failed else 0


def cmd_skills_view(json_output: bool, check_only: bool) -> int:
    """List globally installed skills via ``pnpm dlx skills ls -g``."""
    command = ["pnpm", "dlx", "skills", "ls", "-g"]
    if json_output:
        command.append("--json")
    command_display = shlex.join(command)
    print_section("Agent Skills View")
    if check_only:
        print_status_line("ok", "Plan: list global shared skills catalog")
        print_status_line("hint", f"  command: {command_display}")
        return 0

    shutil_mod = resolve_collab("shutil", shutil)
    subprocess_mod = resolve_collab("subprocess", subprocess)

    if not shutil_mod.which("pnpm"):
        print_status_line("missing", "pnpm not found; cannot run skills catalog view.")
        print_status_line("hint", "  install pnpm first, then rerun: oooconf agents skills view")
        return 1

    print_status_line("info", "Listing global shared skills catalog via pnpm dlx")
    print_status_line("hint", f"  command: {command_display}")
    sys.stdout.flush()
    command[0] = windows_launcher(command[0], shutil_mod.which)
    result = subprocess_mod.run(command)
    if result.returncode != 0:
        print_status_line("fail", "skills list command failed.")
        print_status_line("hint", "  ensure the `skills` package is reachable from pnpm dlx in your environment.")
        return result.returncode
    return 0


def cmd_skills_add(repo_root: Path, config: dict[str, Any], source: str, check_only: bool, sync_now: bool) -> int:
    """Add a shared skill source entry to ``common-data.json``."""
    data = read_json(repo_root, config["common_data_file"])
    skill_specs = data.setdefault("skill_specs", [])
    source_url = canonicalize_skill_source(source)
    name = source.rstrip("/").split("/")[-1]
    spec = {
        "installer": "skills",
        "name": name,
        "source": source_url,
        "description": f"Added via oooconf agents skills add ({source})",
    }
    exists = any(
        str(s.get("installer", "")).lower() == "skills"
        and canonicalize_skill_source(str(s.get("source", ""))) == source_url
        for s in skill_specs
    )
    if not exists:
        skill_specs.append(spec)
    skills = data.setdefault("skills", [])
    if name not in skills:
        skills.append(name)
    if check_only:
        print_status_line("ok", f"Plan: add skill spec '{source_url}'")
        return 0
    write_common_data(repo_root, config, data)
    print_status_line("ok", f"Added skill spec '{source_url}'")
    prompt_fn = resolve_collab("prompt_yes_no", prompt_yes_no)
    should_sync = sync_now or prompt_fn("Sync skills to local agents now?")
    if should_sync:
        return resolve_collab("cmd_skills_sync", cmd_skills_sync)(repo_root, config, check_only=False)
    return 0


def audit_skills(
    repo_root: Path,
    common_data: dict[str, Any],
    *,
    agents: list[str] | None = None,
    fix_broken: bool = False,
) -> dict[str, list[str]]:
    """Audit skill directories for broken symlinks, shadowing copies, wrong targets, missing, and unmanaged entries."""
    skill_dirs = resolve_collab("LOCAL_SKILL_DIRS", LOCAL_SKILL_DIRS)
    shutil_mod = resolve_collab("shutil", shutil)
    private_root = resolve_collab("resolve_private_root", resolve_private_root)(repo_root)

    skill_specs = common_data.get("skill_specs", [])
    skill_hubs = common_data.get("skill_hubs", [])
    hub_specs = discover_hub_skill_specs(repo_root, skill_hubs, skill_specs, private_root=private_root)
    local_specs = [s for s in skill_specs if str(s.get("installer", "")).lower() == "local"] + hub_specs

    wanted = {_normalize_skill_agent(a) for a in agents} if agents else None
    expected_by_agent: dict[str, dict[str, Path]] = {}
    for spec in local_specs:
        for agent, src, target in local_skill_links(repo_root, spec, wanted):
            expected_by_agent.setdefault(agent, {})[target.name] = src

    hub_dir_paths: set[Path] = set()
    for hub in skill_hubs:
        if isinstance(hub, dict) and hub.get("enabled") is not False and hub.get("source_dir"):
            hub_path = resolve_skill_source(repo_root, str(hub["source_dir"]), private_root=private_root)
            if hub_path.exists():
                hub_dir_paths.add(hub_path.resolve())

    findings: dict[str, list[str]] = {
        "broken": [],
        "fixed_broken": [],
        "shadowing": [],
        "wrong_target": [],
        "missing": [],
        "unmanaged": [],
    }

    agents_to_scan = list(wanted) if wanted else [a for a in _DEFAULT_LOCAL_SKILL_AGENTS if a in skill_dirs]
    for agent in sorted(set(agents_to_scan) | set(expected_by_agent)):
        entry = skill_dirs.get(agent)
        if not entry:
            continue
        if entry[0] and not shutil_mod.which(entry[0]):
            continue
        agent_dir = Path(entry[1]).expanduser()
        expected = expected_by_agent.get(agent, {})
        if not agent_dir.is_dir():
            for name, src in sorted(expected.items()):
                findings["missing"].append(f"{agent}/{name} -> {src}")
            continue

        is_hub_dir = agent_dir.resolve() in hub_dir_paths
        present_names: set[str] = set()
        for child in sorted(agent_dir.iterdir(), key=lambda p: p.name.lower()):
            if child.name.startswith(".") or child.name in _IGNORED_SKILL_ENTRIES:
                continue
            present_names.add(child.name)
            if child.is_symlink() and not child.exists():
                if fix_broken:
                    try:
                        child.unlink()
                        findings["fixed_broken"].append(f"{agent}/{child.name} ({child})")
                    except OSError:
                        findings["broken"].append(f"{agent}/{child.name} ({child})")
                else:
                    findings["broken"].append(f"{agent}/{child.name} ({child})")
                continue

            if child.name in expected:
                src = expected[child.name]
                if not child.is_symlink():
                    findings["shadowing"].append(f"{agent}/{child.name} (plain dir shadows {src})")
                elif src.exists() and child.resolve() != src.resolve():
                    findings["wrong_target"].append(f"{agent}/{child.name} -> {child.resolve()} (expected {src})")
            elif not is_hub_dir:
                findings["unmanaged"].append(f"{agent}/{child.name}")

        for name, src in sorted(expected.items()):
            if name not in present_names:
                findings["missing"].append(f"{agent}/{name} -> {src}")

    return findings


def cmd_skills_audit(
    repo_root: Path,
    config: dict[str, Any],
    *,
    agents: list[str] | None = None,
    fix_broken: bool = False,
) -> int:
    """Audit local agent skill directories for broken links, shadowing copies, and drift."""
    common_data = resolve_collab("load_common_data", load_common_data)(repo_root, config, include_local=True)
    findings = audit_skills(repo_root, common_data, agents=agents, fix_broken=fix_broken)

    print_section("Agent Skills Audit")
    if agents:
        print_status_line("hint", f"Agents: {', '.join(agents)}")

    for item in findings["fixed_broken"]:
        print_status_line("ok", f"Removed broken symlink: {item}")
    for item in findings["broken"]:
        print_status_line("fail", f"Broken symlink: {item}")
    for item in findings["shadowing"]:
        print_status_line("warn", f"Shadowing copy: {item}")
    for item in findings["wrong_target"]:
        print_status_line("warn", f"Wrong symlink target: {item}")
    for item in findings["missing"]:
        print_status_line("missing", f"Missing managed link: {item}")
    for item in findings["unmanaged"]:
        print_status_line("info", f"Unmanaged skill: {item}")

    problems = len(findings["broken"]) + len(findings["shadowing"]) + len(findings["wrong_target"])
    if problems == 0 and not findings["missing"]:
        print_status_line("ok", "All audited agent skill directories are clean and in sync.")
    else:
        print_spacer()
        print_status_line(
            "info",
            f"Summary: broken={len(findings['broken'])}, shadowing={len(findings['shadowing'])}, "
            f"wrong_target={len(findings['wrong_target'])}, missing={len(findings['missing'])}, "
            f"unmanaged={len(findings['unmanaged'])}.",
        )
    return 1 if problems > 0 else 0
