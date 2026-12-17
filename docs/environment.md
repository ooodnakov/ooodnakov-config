# Environment and local overrides

Portable tracked environment, machine-local overrides, and the tracked secret references that connect them.

## Tracked and local files

Portable tracked environment belongs in:

- `~/.config/ooodnakov/env/common.sh`
- `~/.config/ooodnakov/env/common.ps1`

Machine-specific or secret values belong in ignored files:

- `~/.config/ooodnakov/local/env.zsh`
- `~/.config/ooodnakov/local/env.ps1`
- `~/.ssh/config.local`

Tracked secret references belong in:

- `~/.config/ooodnakov/secrets/env.template`

## Interactive output

`oooconf` output adapts to where it is printed:

- `OOOCONF_UI=stdout` forces plain piped output even when a console is attached; `OOOCONF_UI=console` is accepted as the explicit opposite.
- `OOOCONF_COLOR=always|never|auto` overrides color detection; `NO_COLOR` disables color, `FORCE_COLOR` enables it.
- `OOOCONF_ASCII=1` replaces Nerd Font icons with ASCII tags.
- `OOOCONF_THEME` and `OOOCONF_COLOR_MODE` select the palette used by every command (`oooconf color` manages them).

On Windows, PowerShell pipes a native command's stdout, so `isatty()` is false there even in a real terminal; commands print through the attached console device instead, which keeps colors, icons, and animated progress live.

## Shell integrations

On Windows, the pwsh profile removes the default `cat` alias when `cat.exe` is on PATH. This lets non-interactive commands use native flags such as `cat -n`. Use `Get-Content -Raw` for PowerShell-specific options. Run `Get-Command cat -All` to check resolution. Interactive Microsoft Coreutils integration also handles quoting through PSReadLine.

SSH host aliases come from `~/.ssh/config`, every file it `Include`s (the tracked managed config is `home/.config/ooodnakov/ssh/config`), and `~/.ssh/config.local`. In both zsh and PowerShell, `z <host>` opens an SSH session when `<host>` is one of those aliases; any other argument keeps the zoxide directory jump. In zsh, `z -- <name>` forces the directory jump when an alias shadows a zoxide entry; in PowerShell, `zi` is the interactive directory picker for that case.

A checkout made under umask 002 leaves the tracked managed SSH config at 0664, and OpenSSH refuses a group/world-writable config (`Bad owner or permissions`), which takes git-over-ssh down with it. `oooconf update` therefore forces that file to 0600 before its first `git pull`, and setup re-applies the mode when it ensures the `Include` line.

In both shells, `y` opens Yazi and changes the shell directory to the directory Yazi exits in. On Windows this also puts Git's `usr\bin` (for `sh`/`file`) on `PATH` and sets `YAZI_FILE_ONE` to Git's `file.exe`.

Tracked shared environment currently covers:

- editor and pager defaults
- `OOODNAKOV_CONFIG_HOME`
- `OOODNAKOV_SHARE_HOME`
- `OOODNAKOV_STATE_HOME`
- `OOODNAKOV_CACHE_HOME`
- `PNPM_HOME`
- `~/.local/bin`
- `~/.local/share/ooodnakov-config/bin`
- `~/.cargo/bin`
- optional `~/.local/bin/env` sourcing when present

Runtime shell artifacts are intentionally not tracked. Zsh history is written under `~/.local/state/ooodnakov-config/zsh/` and the completion dump under `~/.cache/ooodnakov-config/zsh/`.

## OMP links

OMP uses individual links from `home/.omp/`: `agent/config.yml`, `agent/themes/`,
`agent/skills/`, `agent/vibes/`, `extensions/rtk.ts`, and the MCP base file
`agent/mcp.json` (linked as `~/.omp/agent/.mcp.json`). `~/.omp` itself is a
normal local directory, and `~/.omp/agent/mcp.json` is machine-local, so
credentials, per-host MCP servers, databases, sessions, caches, and installed
plugins stay on the machine. OMP's settings file is `config.yml`; legacy
`settings.json` is not managed. See [OMP link migration](symlink-manifest.md#omp-file-and-content-links)
if your existing setup links the whole directory.

## Secrets sync

Additional local-only files you may create per machine:

- `~/.config/ooodnakov/local/env.zsh`
- `~/.config/ooodnakov/local/env.ps1`
- `~/.config/ooodnakov/local/wezterm.lua`
- `~/.config/ooodnakov/local/ghostty.conf`
- `~/.config/task/local/taskrc` for Taskwarrior sync credentials and private overrides

Examples live in [`home/.config/ooodnakov/local`](../home/.config/ooodnakov/local). Taskwarrior's local example lives in [`home/.config/task/local/taskrc.example`](../home/.config/task/local/taskrc.example).

To sync shared secrets across machines, keep Bitwarden references in the tracked template and render local plaintext files on each machine:

- `oooconf secrets login` (configure server, choose `apikey` or `password` login, and unlock)
- `oooconf secrets sync`
- `oooconf secrets sync --dry-run`
- `oooconf secrets doctor`

The generated files stay local and ignored:

- `~/.config/ooodnakov/local/env.zsh`
- `~/.config/ooodnakov/local/env.ps1`

The tracked template supports plain shared values and `bw://item/<item-id>/...` references. Secrets are fetched and decrypted by the built-in Python Bitwarden/Vaultwarden client (`cryptography`, `argon2-cffi`, `keyring` — no external `bw` CLI binary is required). It supports both self-hosted Vaultwarden servers such as `https://vault.example.com` (resolved from `OOODNAKOV_BW_SERVER`, `{DATA_HOME}/ooodnakov-config/bw-server`, or `~/.config/ooodnakov/local/bw-server`) and official Bitwarden cloud (`https://vault.bitwarden.com` / `.eu`).

Credentials, refresh tokens, and unlocked vault keys are persisted in the OS keyring (service `ooodnakov-config.bitwarden`), so once logged in, `oooconf secrets sync` refreshes access tokens automatically without repeated unlocks. On headless systems where no OS keyring is available — or when `OOODNAKOV_KEYRING=off` (`0`, `false`, `no`, `disabled`) is set — state falls back automatically to an ignored `0600` file at `~/.config/ooodnakov/local/bw-state.json`.

Typical Unix flow:

```bash
oooconf install
oooconf secrets login
# or explicitly:
oooconf secrets login --method apikey
oooconf secrets sync
```

Typical PowerShell flow:

```powershell
oooconf install
oooconf secrets login
# or explicitly:
oooconf secrets login --method apikey
oooconf secrets sync
```

If you need to re-unlock manually (or export a `BW_SESSION` override for a single shell), `oooconf secrets unlock` unlocks and persists keys in the keyring/state store; `--raw` prints the base64 64-byte symmetric key and `--shell zsh|bash|sh|pwsh` emits a `BW_SESSION` assignment.

For non-interactive or automated setups, you can skip `login`/`unlock` entirely by setting these environment variables before running `oooconf secrets sync`:

```bash
export BW_CLIENTID="user.xxx"
export BW_CLIENTSECRET="xxx"
export BW_PASSWORD="your-vault-password"
oooconf secrets sync
```

The sync authenticates and derives vault keys in memory, creates missing local env files if needed, and renders them without any manual interaction or stored state.

## Local overrides

Rendered files (`~/.config/ooodnakov/local/env.zsh`, `env.ps1`) contain a `# --- LOCAL OVERRIDES START/END ---` block. Lines inside this section survive every `oooconf secrets sync`, making it safe to add machine-specific env vars that are not tracked in the template. Anything outside the markers is overwritten on each sync.
