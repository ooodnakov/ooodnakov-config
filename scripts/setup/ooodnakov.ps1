param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$Arguments = @()
)

$ErrorActionPreference = "Stop"
if ($null -eq $IsWindows) { $IsWindows = $true }

$RepoRoot = if ($env:OOODNAKOV_REPO_ROOT) {
    $env:OOODNAKOV_REPO_ROOT
} else {
    (Resolve-Path (Join-Path $PSScriptRoot "../..")).Path
}
$SetupScript = Join-Path $RepoRoot "scripts/setup/setup.ps1"
$DeleteScript = Join-Path $RepoRoot "scripts/setup/delete.ps1"
$GenerateLockScript = Join-Path $RepoRoot "scripts/generate/generate_dependency_lock.py"
$UpdatePinsScript = Join-Path $RepoRoot "scripts/update/update_pins.py"
$RenderSecretsScript = Join-Path $RepoRoot "scripts/generate/render_secrets.py"
$AgentsToolScript = Join-Path $RepoRoot "scripts/cli/agents_tool.py"
$FleetSyncScript = Join-Path $RepoRoot "scripts/cli/fleet_sync.py"
$EnvToolScript = Join-Path $RepoRoot "scripts/cli/env_tool.py"
$LifecycleToolScript = Join-Path $RepoRoot "scripts/cli/lifecycle_tool.py"
$TuiAppScript = Join-Path $RepoRoot "scripts/cli/tui_app.py"
$SyncColorThemeScript = Join-Path $RepoRoot "scripts/lib/sync_color_theme.py"
$CommandsFile = Join-Path $RepoRoot "scripts/cli/oooconf-commands.txt"

$KnownShellSubcommands = @("status", "prompt", "prompt-style", "forgit-aliases", "typo-handling", "psfzf-tab", "psfzf-git", "auto-uv-env")
$KnownShellForgitModes = @("plain", "forgit", "status")
$KnownShellTypoModes = @("silent", "suggest", "help", "status")
$KnownShellPsfzfModes = @("enabled", "disabled", "status")
$KnownShellAutoUvModes = @("disabled", "existing", "enabled", "quiet", "status")
$KnownShellPromptModes = @("p10k", "ohmyposh", "status")
$KnownShellPromptStyleModes = @("verbose", "concise", "status")
$KnownColorThemes = @("default", "catppuccin", "gruvbox", "nord", "tokyonight", "noctalia")
$KnownColorModes = @("dark", "light")
$KnownWmSubcommands = @("status", "set", "start", "stop", "reload", "bar", "komorebi")
$KnownWmOptions = @("komorebi", "glazewm")
$KnownBarSubcommands = @("set", "zebar-config", "stop", "start", "reload")
$KnownBarTypes = @("zebar", "yabs")
$LocalOverridesStart = "# --- LOCAL OVERRIDES START ---"
$LocalOverridesEnd = "# --- LOCAL OVERRIDES END ---"
$ForgitAliasVar = "OOODNAKOV_FORGIT_ALIAS_MODE"
$TypoHandlingVar = "OOODNAKOV_TYPO_HANDLING_MODE"
$PsfzfTabVar = "OOODNAKOV_PSFZF_TAB"
$PsfzfGitVar = "OOODNAKOV_PSFZF_GIT"
$PoshGitVar = "OOODNAKOV_POSH_GIT"
$AutoUvEnvVar = "AUTO_UV_ENV_QUIET"
$OoodnakovAutoUvEnvModeVar = "OOODNAKOV_AUTO_UV_ENV_MODE"
$OooconfThemeVar = "OOOCONF_THEME"
$OooconfColorModeVar = "OOOCONF_COLOR_MODE"
$OooconfOmpConfigVar = "OOOCONF_OMP_CONFIG"
$OooconfZshPromptVar = "OOOCONF_ZSH_PROMPT"
$OooconfPromptStyleVar = "OOOCONF_PROMPT_STYLE"
$UiAscii = @{
    section = "=="
    ok = "[ok]"
    warn = "[warn]"
    fail = "[fail]"
    missing = "[missing]"
    outdated = "[outdated]"
    info = "[info]"
    hint = "->"
    bullet = "-"
}
$UiNerd = @{
    section = 0xF054
    ok = 0xF00C
    warn = 0xF071
    fail = 0xF057
    missing = 0xF057
    outdated = 0xF017
    info = 0xF05A
    hint = 0xF061
    bullet = 0xF111
}
$UiAnsi = @{
    Reset = "$([char]27)[0m"
    Bold = "$([char]27)[1m"
    Section = ""
    Ok = ""
    Warn = ""
    Fail = ""
    Info = ""
    Muted = ""
}

# Run a Python script, preferring `uv run` when available.
. (Join-Path $RepoRoot "scripts/setup/lib/oooconf-ui.ps1")
. (Join-Path $RepoRoot "scripts/setup/lib/oooconf-shell.ps1")
. (Join-Path $RepoRoot "scripts/setup/lib/oooconf-color.ps1")
. (Join-Path $RepoRoot "scripts/setup/lib/oooconf-wm.ps1")
. (Join-Path $RepoRoot "scripts/setup/lib/oooconf-bar.ps1")
. (Join-Path $RepoRoot "scripts/setup/lib/oooconf-help.ps1")
. (Join-Path $RepoRoot "scripts/setup/lib/oooconf-delta.ps1")
. (Join-Path $RepoRoot "scripts/setup/lib/oooconf-dispatch.ps1")
$KnownCommands = Get-KnownCommands


if ($MyInvocation.InvocationName -eq ".") {
    return
}

$dryRunRequested = $false
$yesOptionalRequested = $false
$skipDepsRequested = $false
$allDepsRequested = $false
$latestDepsRequested = $false
$profileRequested = $null
$command = $null
$remaining = [System.Collections.Generic.List[string]]::new()

for ($i = 0; $i -lt $Arguments.Count; $i++) {
    $arg = $Arguments[$i]
    switch ($arg) {
        "-C" {
            if ($i + 1 -ge $Arguments.Count) {
                throw "Missing value for $arg"
            }
            $RepoRoot = $Arguments[$i + 1]
            $i++
        }
        "--repo-root" {
            if ($i + 1 -ge $Arguments.Count) {
                throw "Missing value for $arg"
            }
            $RepoRoot = $Arguments[$i + 1]
            $i++
        }
        "--print-repo-root" {
            Write-Output $RepoRoot
            exit 0
        }
        "-V" {
            Write-UiLine -Role info -Message "oooconf $(Get-Version)"
            Write-UiLine -Role info -Message $RepoRoot
            exit 0
        }
        "--version" {
            Write-UiLine -Role info -Message "oooconf $(Get-Version)"
            Write-UiLine -Role info -Message $RepoRoot
            exit 0
        }
        "-h" {
            if ($i + 1 -lt $Arguments.Count -and -not $Arguments[$i + 1].StartsWith("-")) {
                Show-CommandUsage (Resolve-CommandAlias -CommandName $Arguments[$i + 1])
            } else {
                Show-Usage
            }
            exit 0
        }
        "--help" {
            if ($i + 1 -lt $Arguments.Count -and -not $Arguments[$i + 1].StartsWith("-")) {
                Show-CommandUsage (Resolve-CommandAlias -CommandName $Arguments[$i + 1])
            } else {
                Show-Usage
            }
            exit 0
        }
        "-n" {
            $dryRunRequested = $true
        }
        "--dry-run" {
            $dryRunRequested = $true
        }
        "--yes-optional" {
            $yesOptionalRequested = $true
        }
        "--skip-deps" {
            $skipDepsRequested = $true
        }
        "--no-deps" {
            $skipDepsRequested = $true
        }
        "--all" {
            $allDepsRequested = $true
        }
        "--latest" {
            $latestDepsRequested = $true
        }
        "--profile" {
            if ($i + 1 -ge $Arguments.Count) {
                throw "Missing value for --profile"
            }
            $profileRequested = $Arguments[$i + 1]
            $i++
        }
        "help" {
            if ($i + 1 -lt $Arguments.Count) {
                Show-CommandUsage (Resolve-CommandAlias -CommandName $Arguments[$i + 1])
            } else {
                Show-Usage
            }
            exit 0
        }
        "version" {
            Write-UiLine -Role info -Message "oooconf $(Get-Version)"
            Write-UiLine -Role info -Message $RepoRoot
            exit 0
        }
        default {
            $command = Resolve-CommandAlias -CommandName $arg
            for ($j = $i + 1; $j -lt $Arguments.Count; $j++) {
                $remaining.Add($Arguments[$j])
            }
            break
        }
    }

    if ($command) {
        break
    }
}

if (-not $command) {
    if ($dryRunRequested) {
        $command = "install"
    } else {
        Show-Usage
        exit 0
    }
}

if ($latestDepsRequested -and $command -ne "deps") {
    throw "--latest is only supported for oooconf deps"
}


if (Test-ShouldNormalizeGlobalFlags -CommandName $command) {
    $normalizedRemaining = @()
    for ($i = 0; $i -lt $remaining.Count; $i++) {
        $arg = $remaining[$i]
        switch ($arg) {
            "-n" { $dryRunRequested = $true }
            "--dry-run" { $dryRunRequested = $true }
            "--yes-optional" { $yesOptionalRequested = $true }
            "--skip-deps" { $skipDepsRequested = $true }
            "--no-deps" { $skipDepsRequested = $true }
            "--all" { $allDepsRequested = $true }
            "--profile" {
                if ($i + 1 -ge $remaining.Count) {
                    throw "Missing value for --profile"
                }
                $profileRequested = $remaining[$i + 1]
                $i++
            }
            default { $normalizedRemaining += $arg }
        }
    }
    $remaining = $normalizedRemaining
}

$env:OOODNAKOV_REPO_ROOT = $RepoRoot
if ($yesOptionalRequested) {
    $env:OOODNAKOV_INSTALL_OPTIONAL = "always"
}
if ($profileRequested) {
    $env:OOODNAKOV_PROFILE = $profileRequested
}
if ($latestDepsRequested) {
    $env:OOODNAKOV_DEPS_LATEST = "1"
}


switch ($command) {
    "install" {
        Invoke-SetupCommand -SetupCommand "install" -SupportsDryRun -RemainingArgs $remaining
    }
    "deps" {
        Invoke-SetupCommand -SetupCommand "deps" -SupportsDryRun -RemainingArgs $remaining
    }
    "update" {
        Invoke-SetupCommand -SetupCommand "update" -SupportsDryRun -RemainingArgs $remaining
    }
    "delete" {
        Invoke-DeleteCommand -CommandName "delete" -DeleteMode "restore" -RemainingArgs $remaining
    }
    "remove" {
        Invoke-DeleteCommand -CommandName "remove" -DeleteMode "remove" -RemainingArgs $remaining
    }
    "doctor" {
        Run-Python -ScriptPath $LifecycleToolScript -ScriptArgs (@("--repo-root", $RepoRoot, "doctor") + $remaining)
        if ($global:LASTEXITCODE -ne 0) {
            throw "oooconf doctor failed (exit $global:LASTEXITCODE)"
        }
    }
    "status" {
        Run-Python -ScriptPath $LifecycleToolScript -ScriptArgs (@("--repo-root", $RepoRoot, "status") + $remaining)
    }
    "snapshot" {
        Assert-NoDryRun -CommandName "snapshot"
        Run-Python -ScriptPath $LifecycleToolScript -ScriptArgs (@("--repo-root", $RepoRoot, "snapshot") + $remaining)
    }
    "tui" {
        $tuiArgs = @("--repo-root", $RepoRoot) + $remaining
        $isRedirected = $false
        try {
            $isRedirected = [Console]::IsOutputRedirected
        } catch {
            $isRedirected = $true
        }
        if ($remaining -contains "--list" -or $remaining -contains "-h" -or $remaining -contains "--help" -or $isRedirected) {
            Run-Python -ScriptPath $TuiAppScript -ScriptArgs $tuiArgs
        } else {
            Invoke-PythonInteractive -ScriptPath $TuiAppScript -ScriptArgs $tuiArgs
        }
    }
    "plan" {
        Run-Python -ScriptPath (Join-Path $RepoRoot "scripts/cli/operation_plan.py") -ScriptArgs (@("--repo-root", $RepoRoot) + $remaining)
    }
    "apply" {
        Assert-NoDryRun -CommandName "apply"
        Run-Python -ScriptPath (Join-Path $RepoRoot "scripts/cli/transaction_apply.py") -ScriptArgs (@("--repo-root", $RepoRoot) + $remaining + @("apply"))
    }
    "rollback" {
        Assert-NoDryRun -CommandName "rollback"
        Run-Python -ScriptPath (Join-Path $RepoRoot "scripts/cli/transaction_apply.py") -ScriptArgs (@("--repo-root", $RepoRoot, "rollback") + $remaining)
    }
    "dry-run" {
        if ($dryRunRequested) {
            throw "Use either dry-run or --dry-run, not both"
        }
        Run-Python -ScriptPath (Join-Path $RepoRoot "scripts/cli/operation_plan.py") -ScriptArgs (@("--repo-root", $RepoRoot) + $remaining)
    }
    "lock" {
        $lockArgs = $remaining
        if ($dryRunRequested) {
            $lockArgs = @("--dry-run") + $lockArgs
        }
        Run-Python -ScriptPath $GenerateLockScript -ScriptArgs $lockArgs
    }
    "update-pins" {
        $updatePinsArgs = $remaining
        if ($dryRunRequested) {
            $updatePinsArgs = @("--dry-run") + $updatePinsArgs
        }
        Run-Python -ScriptPath $UpdatePinsScript -ScriptArgs $updatePinsArgs
    }
    "completions" {
        Invoke-SetupCommand -SetupCommand "completions" -SupportsDryRun -RemainingArgs $remaining
    }
    "secrets" {
        Invoke-PythonInteractive -ScriptPath $RenderSecretsScript -ScriptArgs (@("--repo-root", $RepoRoot) + $remaining)
    }
    "env" {
        Assert-NoDryRun -CommandName "env"
        Invoke-PythonInteractive -ScriptPath $EnvToolScript -ScriptArgs $remaining
    }
    "shell" {
        Invoke-ShellCommand -ShellArgs $remaining
    }
    "color" {
        Invoke-ColorCommand -ColorArgs $remaining
    }
    "delta" {
        Invoke-DeltaCommand -DeltaArgs $remaining
    }
    "agents" {
        if ($remaining.Count -eq 0) {
            if ($dryRunRequested) {
                throw "--dry-run is not supported for agents"
            }
            Show-CommandUsage "agents"
            exit 0
        }
        if ($remaining.Count -eq 1 -and $remaining[0] -in @("-h", "--help", "help")) {
            Show-CommandUsage "agents"
            exit 0
        }
        # Subcommands own --dry-run and --all, so forward the hoisted global flags at the end.
        $agentsFlags = @()
        if ($allDepsRequested) {
            $agentsFlags += "--all"
        }
        if ($dryRunRequested) {
            $agentsFlags += "--dry-run"
        }
        Require-PythonRuntime
        Run-Python -ScriptPath $AgentsToolScript -ScriptArgs (@("--repo-root", $RepoRoot) + $remaining + $agentsFlags)
    }
    "fleet" {
        if ($remaining.Count -eq 0 -or $remaining[0] -in @("-h", "--help", "help")) {
            Show-CommandUsage "fleet"
            exit 0
        }
        # Subcommands own --dry-run and --all, so forward the hoisted global flags at the end.
        $fleetFlags = @()
        if ($allDepsRequested) {
            $fleetFlags += "--all"
        }
        if ($dryRunRequested) {
            $fleetFlags += "--dry-run"
        }
        Require-PythonRuntime
        Run-Python -ScriptPath $FleetSyncScript -ScriptArgs (@("--repo-root", $RepoRoot) + $remaining + $fleetFlags)
    }
    "wm" {
        if ($remaining.Count -ge 2 -and $remaining[0] -eq "bar" -and $remaining[1] -in @("-h", "--help")) {
            Show-CommandUsage "wm bar"
            exit 0
        }
        if ($remaining.Count -ge 1 -and $remaining[0] -in @("-h", "--help")) {
            Show-CommandUsage "wm"
            exit 0
        }
        Invoke-WmCommand -WmArgs $remaining
    }
    "link" {
        if ($remaining.Count -gt 0 -and $remaining[0] -in @("-h", "--help", "help")) {
            Run-Python -ScriptPath (Join-Path $RepoRoot "scripts/link_manager.py") -ScriptArgs @("--help")
        } else {
            Invoke-SetupCommand -SetupCommand "link" -SupportsDryRun -RemainingArgs $remaining
        }
    }
    default {
        $suggestion = Get-CommandSuggestion -InputCommand $command
        Write-UnknownCommandMessage -Message "Unknown command: $command" -Suggestion $suggestion
        throw "Unknown command: $command"
    }
}

exit $LASTEXITCODE
