# Agent policy management

The `oooconf agents` command family detects, renders, and keeps shared agent policy, MCP servers, skills, and provider settings in sync across the configured agent CLIs.

## Commands

```bash
oooconf agents detect
oooconf agents sync
oooconf agents sync --check
oooconf agents sync --agents claude
oooconf agents doctor
oooconf agents mcp sync
oooconf agents mcp sync --servers context7
oooconf agents mcp status
oooconf agents rtk init
oooconf agents provider sync minimax
oooconf agents provider sync minimax --agents codex
oooconf agents skills sync
oooconf agents skills sync --local-only --agents antigravity codex omp
oooconf agents skills audit
oooconf agents skills audit --fix
oooconf agents skills view
oooconf agents install --check
oooconf agents install
oooconf agents install codex qwen
oooconf agents install --all
oooconf agents update
oooconf agents install-scripts-build
```

## Shared policy sources

Edit shared rules in `common-text.md` and run `oooconf agents sync` to update global instructions. Keep the root `AGENTS.md` project-specific so agents loading both files see the policy once.

In indexed projects the shared policy directs agents to CodeGraph via MCP or the CLI. Pass the resulting paths and relationships to delegated agents. OMP task subagents receive their own short guidance via `RULES.md` because they do not inherit `AGENTS.md`. `oooconf agents sync --agents omp` registers `codegraph serve --mcp --no-telemetry` using `PATH`. Other clients can use an existing MCP installation or `codegraph explore`. Sync does not initialize project indexes or replace installer-managed CodeGraph blocks outside the oooconf markers.

The shared AGENTS policy snippets are configured in:

- `home/.config/ooodnakov/agents/config.json`
- `home/.config/ooodnakov/agents/common-text.md`
- `home/.config/ooodnakov/agents/common-data.json` (structured MCP + skills data)
- `<PRIVATE_ROOT>/agents/data.json` (optional private overlay auto-discovered via `scripts/lib/private_overlay.py`, supporting private `mcp_servers`, `skill_specs`, `skill_hubs`, and `mcp_gateways`)
- `~/.config/ooodnakov/local/agents/data.json` (machine-local overrides merged on top of the private overlay)
- `home/.config/ooodnakov/agents/extras/<agent>.md` (per-agent inserts, referenced by `extra_text_file`)
- `docs/agents-config-research.md` (cross-agent config model comparison and rationale)

### Overlay features (`mcp_servers`, `skill_hubs`, `mcp_gateways`)

- **Per-agent MCP filtering:** any `mcp_servers.<name>` entry may set `agents` (allowlist), `exclude_agents` (denylist), or `enabled: false` (or `null` in an overlay) to scope where `oooconf agents sync` and `oooconf agents doctor` apply it.
- **Local MCP gateways:** `mcp_gateways` entries (e.g., `~/mcp/gateway` with `servers_file`, `sync_command`, `check_command`, `doctor_command`) let a local HTTP gateway own its declared servers without colliding with portable fallbacks in `common-data.json`. `oooconf agents sync`, `oooconf agents mcp sync`, and `oooconf agents doctor` delegate sync/check runs to configured gateways when their directory exists locally.
- **Skill hubs & audit:** `skill_hubs` entries (`source_dir`, `agents`, `exclude`, `exclude_agents`) automatically project every `<dir>/SKILL.md` folder from a shared hub (such as `{PRIVATE_ROOT}/agents/skills` or `~/.agents/skills`) into target agents as symlinks, with explicit local `skill_specs` taking precedence. Use `oooconf agents skills sync --local-only` for fast offline symlink sync, and `oooconf agents skills audit [--fix]` to detect broken symlinks, shadowing copies, and drift.

An `agent_configs` entry may set `extra_text_file`, a repo-relative Markdown file whose contents are appended inside that target's managed block under `## Agent-specific instructions`. Extras stay inside the `oooconf:agents-common` markers, so they are replaced on every sync and never accumulate; targets without the key render the shared block unchanged. Markdown targets may also set `extra_only: true`, `create_if_dir_exists`, and `frontmatter` to emit a standalone modular rule containing only `## Agent-specific instructions` (preventing duplication when an agent cumulatively reads another managed shared file). Examples:

- Oh My Pi: `extras/omp.md` adds delegation, shell and session guidance to `~/.omp/agent/AGENTS.md` for the main agent. `extras/omp-rules.md` syncs separately to `~/.omp/agent/RULES.md` so both the main agent and task subagents receive the same search, batching, retry and output rules. Use `/new` or `/clear` to reload them.
- Antigravity (`extras/antigravity.md`, synced as an `extra_only` modular rule in `~/.gemini/config/rules/antigravity.md` while sharing `~/.gemini/AGENTS.md`): narrow-first search, large-file slicing, bounded command output, prefix-cache-aware subagent use, and asynchronous completion.

## Sync behavior

`oooconf agents doctor` also checks common MCP/skills markers against default agent config paths by format (JSON, TOML, YAML). Use `oooconf agents doctor --strict-config-paths` to fail when none of an agent's documented default config paths exist locally.
`oooconf agents sync` targets every configured global agent config by default and is idempotent. Pass agent keys such as `--agents claude codex` to narrow it, or `--select` to choose interactively. `--check` exits non-zero when any target is stale; `--dry-run` prints the same plan without writing.
`oooconf agents install` installs missing configured agent CLIs by default. Pass one or more agent keys such as `codex qwen`, `--missing` for explicit missing-only mode, or `--all` to install or upgrade every configured agent CLI. `--check` and `--dry-run` preview the installer commands and post-install steps without running them.
`oooconf agents update` updates only agent CLIs that are currently installed on `PATH`, routes pnpm-preferred agents through `pnpm add -g <package>@latest` (falling back to `npm install -g` when pnpm is unavailable), and reruns configured post-install steps.

## Providers

`oooconf agents sync` understands both stdio entries (`command`/`args`) and remote HTTP entries (`type`/`url`/`headers`) in `common-data.json`, rendering each agent's native shape: `type`+`url` for Claude Code, Oh My Pi, and Pi, `serverUrl` for Antigravity (`~/.gemini/config/mcp_config.json`), `type = "remote"` for OpenCode, and `[mcp_servers.<name>]` with `http_headers` tables for Codex. MCP `env_vars` shorthands resolve. `{env_var}`/`$env_var` placeholders are kept verbatim unless `--materialize-secrets` is passed, so generated configs stay secret-free by default.
`oooconf agents provider sync minimax` configures MiniMax-M2.7 backends for Claude Code (`~/.claude/settings.json`), OpenCode (`~/.config/opencode/opencode.json`), and Codex CLI (`~/.codex/config.toml`) while keeping `MINIMAX_API_KEY` in the local environment by default for Codex/OpenCode; Claude Code also needs `ANTHROPIC_AUTH_TOKEN` exported to the MiniMax key unless `--materialize-secrets` is intentionally used on private machine config.
