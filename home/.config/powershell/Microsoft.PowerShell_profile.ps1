$ConfigRoot = Join-Path $HOME ".config/ooodnakov"
$DefaultPromptConfig = Join-Path $HOME ".config/ohmyposh/ooodnakov.omp.json"
$SourcePromptConfig = Join-Path (Split-Path $PSScriptRoot -Parent) "ohmyposh/ooodnakov.omp.json"
$PromptConfig = if ($env:OOOCONF_OMP_CONFIG -and (Test-Path $env:OOOCONF_OMP_CONFIG)) {
    $env:OOOCONF_OMP_CONFIG
} elseif (Test-Path $SourcePromptConfig) {
    $SourcePromptConfig
} elseif (Test-Path $DefaultPromptConfig) {
    $DefaultPromptConfig
} else {
    $null
}
$SharedEnv = Join-Path $ConfigRoot "env/common.ps1"
$LocalEnv = Join-Path $ConfigRoot "local/env.ps1"
$LocalBin = Join-Path $HOME ".local/bin"

# x-cmd is no longer started. Inherited shells and the persisted user PATH can
# still carry its bin directories, so drop them from this session's PATH.
if ($env:PATH -and $env:PATH.IndexOf('.x-cmd.root', [System.StringComparison]::OrdinalIgnoreCase) -ge 0) {
    $keptPathParts = [System.Collections.Generic.List[string]]::new()
    foreach ($pathPart in $env:PATH.Split([IO.Path]::PathSeparator)) {
        if ($pathPart -and $pathPart -notmatch '[\\/]\.x-cmd\.root([\\/]|$)') {
            $keptPathParts.Add($pathPart)
        }
    }
    $env:PATH = $keptPathParts -join [IO.Path]::PathSeparator
}

if (Test-Path $LocalBin) {
    $pathParts = @($env:PATH -split [IO.Path]::PathSeparator | Where-Object { $_ })
    if ($pathParts -notcontains $LocalBin) {
        $env:PATH = "$LocalBin$([IO.Path]::PathSeparator)$env:PATH"
    }
}

# Explorer-launched terminals can inherit a PATH without the per-user
# WindowsApps alias directory. oh-my-posh is installed there, so add it
# before the prompt initialisation below.
$WindowsApps = Join-Path $env:LOCALAPPDATA "Microsoft\WindowsApps"
if ((Test-Path $WindowsApps) -and (($env:PATH -split [IO.Path]::PathSeparator) -notcontains $WindowsApps)) {
    $env:PATH = "$WindowsApps$([IO.Path]::PathSeparator)$env:PATH"
}

# yazi is installed through WinGet; its Links directory holds the shim.
$WinGetLinks = Join-Path $env:LOCALAPPDATA "Microsoft\WinGet\Links"
if ((Test-Path $WinGetLinks) -and (($env:PATH -split [IO.Path]::PathSeparator) -notcontains $WinGetLinks)) {
    $env:PATH = "$WinGetLinks$([IO.Path]::PathSeparator)$env:PATH"
}

# Scoop keeps every app shim, scoop.cmd included, in ~/scoop/shims. The scoop
# installer adds that directory to the user PATH, but anything that rewrites
# the user PATH drops it again (this machine's lost it), so restore it for the
# session whenever the install is present.
$ScoopShims = Join-Path $HOME "scoop\shims"
if ((Test-Path $ScoopShims) -and (($env:PATH -split [IO.Path]::PathSeparator) -notcontains $ScoopShims)) {
    $env:PATH = "$ScoopShims$([IO.Path]::PathSeparator)$env:PATH"
}

# Git's POSIX tools (sh, gzip, ...) are used by Yazi previewers. Append them
# so Windows binaries with the same name keep precedence.
$gitUsrBin = Join-Path $env:ProgramFiles "Git\usr\bin"
if ((Test-Path $gitUsrBin) -and (($env:PATH -split [IO.Path]::PathSeparator) -notcontains $gitUsrBin)) {
    $env:PATH = "$env:PATH$([IO.Path]::PathSeparator)$gitUsrBin"
}

$CacheDir = if ($env:LOCALAPPDATA) {
    Join-Path $env:LOCALAPPDATA "ooodnakov/cache"
} else {
    Join-Path $ConfigRoot "cache"
}
if (-not (Test-Path $CacheDir)) { New-Item -ItemType Directory -Path $CacheDir -ErrorAction SilentlyContinue }

function Test-InteractiveConsoleHost {
    return (
        -not [Console]::IsInputRedirected -and
        -not [Console]::IsOutputRedirected -and
        $Host.Name -eq 'ConsoleHost'
    )
}

# OpenSSH ConPTY and some Windows launchers inherit the system OEM codepage
# (for example CP437 on en-US systems), turning localized Cyrillic messages
# (such as the post-profile load-time banner) into '????' and corrupting UTF-8
# output. Force BOM-less UTF-8 on Windows before prompt tools capture it.
if ($env:OS -eq 'Windows_NT') {
    try {
        $utf8NoBom = [System.Text.UTF8Encoding]::new($false)
        [Console]::InputEncoding = $utf8NoBom
        [Console]::OutputEncoding = $utf8NoBom
        $OutputEncoding = $utf8NoBom
        Remove-Variable utf8NoBom -ErrorAction SilentlyContinue
    } catch {
        # Skip console encoding changes when the host has no console handle.
    }
}

# `Get-Module -ListAvailable` parses every manifest on PSModulePath (30-80 ms);
# a directory probe per module root answers "is it installed" in about a
# millisecond, and Import-Module still reports a broken manifest.
function Test-ModuleAvailable {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Name
    )

    foreach ($moduleRoot in ($env:PSModulePath -split [IO.Path]::PathSeparator)) {
        if (-not $moduleRoot) { continue }
        if (Test-Path -LiteralPath (Join-Path $moduleRoot $Name) -PathType Container) {
            return $true
        }
    }
    return $false
}

# ---[ PLUGINS & CONFIG ]---

# Optimized Oh My Posh initialization (interactive-only: prompt rendering)
if (
    (Test-InteractiveConsoleHost) -and
    $PromptConfig -and
    (Test-Path $PromptConfig) -and
    (Get-Command oh-my-posh -ErrorAction SilentlyContinue)
) {
    $ompCache = Join-Path $CacheDir "oh-my-posh.ps1"
    if (-not (Test-Path $ompCache) -or (Get-Item $PromptConfig).LastWriteTime -gt (Get-Item $ompCache).LastWriteTime) {
        oh-my-posh init pwsh --config $PromptConfig --print > $ompCache
    }
    . $ompCache
}

# SSH host aliases from ~/.ssh/config, ~/.ssh/config.local, and every
# Include'd file (mirrors _oooconf_ssh_hosts in the zsh dotfiles). Wildcard
# patterns are not connectable aliases, so they are dropped.
function Get-OooconfSshHosts {
    $pending = [System.Collections.Generic.Queue[string]]::new()
    $pending.Enqueue((Join-Path $HOME ".ssh/config"))
    $pending.Enqueue((Join-Path $HOME ".ssh/config.local"))
    $seen = [System.Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
    $hosts = [System.Collections.Generic.List[string]]::new()

    while ($pending.Count -gt 0) {
        $pattern = $pending.Dequeue()
        foreach ($resolved in @(Get-Item -Path $pattern -ErrorAction SilentlyContinue)) {
            if (-not $seen.Add($resolved.FullName)) { continue }

            foreach ($line in [System.IO.File]::ReadAllLines($resolved.FullName)) {
                $text = ($line -replace '#.*$', '').Trim()
                if (-not $text) { continue }

                $parts = $text -split '\s+', 2
                $keyword = $parts[0].ToLowerInvariant()
                $rest = if ($parts.Length -gt 1) { $parts[1] } else { '' }

                switch ($keyword) {
                    'host' {
                        foreach ($alias in ($rest -split '\s+')) {
                            if ($alias) { $hosts.Add($alias) }
                        }
                    }
                    'include' {
                        foreach ($includePattern in ($rest -split '\s+')) {
                            if (-not $includePattern) { continue }
                            $expanded = $includePattern -replace '^~', $HOME
                            if (-not [System.IO.Path]::IsPathRooted($expanded)) {
                                $expanded = Join-Path (Join-Path $HOME ".ssh") $expanded
                            }
                            $pending.Enqueue($expanded)
                        }
                    }
                }
            }
        }
    }

    $hosts | Where-Object { $_ -notmatch '[*?]' } | Select-Object -Unique
}

# Yazi shell wrapper, mirroring the zsh `y` function: run yazi, then change
# directory to the one it left (yazi writes it to --cwd-file on exit).
function global:y {
    $tmp = Join-Path $env:TEMP ("yazi-cwd-{0}.tmp" -f [guid]::NewGuid().ToString("N"))
    try {
        # With no arguments, open Yazi on the current directory instead of
        # letting it fall back to $HOME.
        if ($args.Count -eq 0) {
            & yazi "$PWD" --cwd-file="$tmp"
        } else {
            & yazi @args --cwd-file="$tmp"
        }
        $cwd = Get-Content -LiteralPath $tmp -Raw -ErrorAction SilentlyContinue
        if ($cwd) {
            $cwd = $cwd.Trim()
            if ($cwd -and $cwd -ne $PWD.Path -and (Test-Path -LiteralPath $cwd -PathType Container)) {
                Set-Location -LiteralPath $cwd
            }
        }
    } finally {
        Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue
    }
}

# Optimized zoxide initialization
if (Get-Command zoxide -ErrorAction SilentlyContinue) {
    $zoxideCache = Join-Path $CacheDir "zoxide.ps1"
    if (-not (Test-Path $zoxideCache)) {
        zoxide init powershell > $zoxideCache
    }
    . $zoxideCache

    # `z <ssh-host>` connects over SSH for Host aliases from SSH config; every
    # other argument keeps zoxide's directory jump. `zi` stays the interactive
    # directory picker when a host alias shadows a zoxide entry. zoxide installs
    # z as an alias, and aliases win over functions, so remove it first.
    if (Test-Path Alias:z) {
        Remove-Item Alias:z -Force
    }

    function global:z {
        if ($args.Count -gt 0 -and $args[0] -notlike '-*') {
            $sshHosts = @(Get-OooconfSshHosts)
            if ($sshHosts -contains $args[0]) {
                ssh @args
                return
            }
        }
        __zoxide_z @args
    }
}

# Worktrunk uses git-wt on Windows to avoid the Windows Terminal alias.
# `config shell init` spawns the tool (~80ms) and its output only changes when
# the tool is upgraded, so cache it next to the other generated init scripts.
# The generated file must be dot-sourced at script scope: it defines a git-wt
# function (not a global: one) that has to outlive this block.
$worktrunkTool = if (Get-Command git-wt -ErrorAction SilentlyContinue) {
    'git-wt'
} elseif ($env:OS -ne 'Windows_NT' -and (Get-Command wt -ErrorAction SilentlyContinue)) {
    'wt'
} else {
    $null
}

if ($worktrunkTool) {
    $worktrunkCache = Join-Path $CacheDir "$worktrunkTool.ps1"
    $worktrunkExe = Get-Item -LiteralPath (
        Get-Command $worktrunkTool -CommandType Application | Select-Object -First 1
    ).Source -ErrorAction SilentlyContinue
    if (
        -not (Test-Path -LiteralPath $worktrunkCache) -or
        ($worktrunkExe -and $worktrunkExe.LastWriteTime -gt (Get-Item -LiteralPath $worktrunkCache).LastWriteTime)
    ) {
        & $worktrunkTool config shell init powershell | Out-String | Set-Content -LiteralPath $worktrunkCache
    }
    . $worktrunkCache
}

# Ensure Update-Venv runs on every prompt (handles cd, z, zi, etc.)
# We do this AFTER oh-my-posh and zoxide have potentially wrapped the prompt
$oldPrompt = $function:prompt
function global:prompt {
    Update-Venv
    if ($oldPrompt) { & $oldPrompt }
    else { "PS $($executionContext.SessionState.Path.CurrentLocation)$('>' * ($nestedPromptLevel + 1)) " }
}

if (Test-Path $SharedEnv) {
    . $SharedEnv
}

if (Test-Path $LocalEnv) {
    . $LocalEnv
}

# posh-git prompt status duplicates the oh-my-posh git segment (~290ms import);
# opt in with OOODNAKOV_POSH_GIT=enabled for its branch-name tab completions.
# Completions only exist in an interactive console, so scripts skip the import.
if (
    $env:OOODNAKOV_POSH_GIT -eq 'enabled' -and
    (Test-InteractiveConsoleHost) -and
    (Test-ModuleAvailable posh-git)
) {
    Import-Module posh-git -ErrorAction SilentlyContinue
}

$FzfUnifiedManifest = @(
    (Join-Path $HOME '.config/powershell/fzf-unified/PwshFzfUnified.psd1'),
    (Join-Path $PSScriptRoot 'fzf-unified/PwshFzfUnified.psd1')
) | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
if ((Test-InteractiveConsoleHost) -and (Test-ModuleAvailable PSReadLine) -and $FzfUnifiedManifest) {
    # -Force makes a manual `. $PROFILE` pick up edits: without it an already
    # loaded module keeps its old key bindings until a new shell starts.
    Import-Module $FzfUnifiedManifest -Force -DisableNameChecking -ErrorAction SilentlyContinue
    # Rebind explicitly after a forced reload so an existing PSReadLine session
    # cannot retain a handler scriptblock from the previous module instance.
    try {
        Unregister-FzfUnifiedKeyBindings -ErrorAction SilentlyContinue
        Register-FzfUnifiedKeyBindings -ErrorAction SilentlyContinue
    } catch { }
    if (Get-Command Set-FzfUnifiedOption -ErrorAction SilentlyContinue) {
        Set-FzfUnifiedOption -TransientPromptHandler {
            try { if ($global:_ompTransientPrompt) { Set-TransientPrompt } } catch { }
        }
    }
}

Set-Alias oooconf oooconf.ps1 -ErrorAction SilentlyContinue

# PSReadLine configuration is prompt/tab-completion work - skip it in
# redirected/non-interactive hosts so scripts and runspaces start fast.
if ((Test-InteractiveConsoleHost) -and (Test-ModuleAvailable PSReadLine)) {
    Set-PSReadLineOption -HistorySearchCursorMovesToEnd

    # Prediction rendering fails in redirected/non-VT hosts (for example RTK-wrapped commands).
    if (Test-InteractiveConsoleHost) {
        try {
            Set-PSReadLineOption -PredictionSource HistoryAndPlugin
            Set-PSReadLineOption -PredictionViewStyle InlineView
        } catch {
            # Skip predictive suggestions when the current host cannot render them.
        }
    }

    Set-PSReadLineKeyHandler -Key "Ctrl+Spacebar" -Function MenuComplete

    Set-PSReadLineKeyHandler -Chord Alt+b -Function BackwardWord
    Set-PSReadLineKeyHandler -Chord Alt+f -Function ForwardWord
}

Set-Alias ll Get-ChildItem

# Non-interactive shells skip the coreutils PSReadLine rewrite.
if ($IsWindows -and (Get-Alias cat -Scope Global -ErrorAction Ignore).Definition -eq 'Get-Content' -and
    (Get-Command cat.exe -CommandType Application -ErrorAction Ignore)) {
    Remove-Alias cat -Scope Global
}

function gst {
    git status @args
}

function gc {
    git commit -v @args
}

function gp {
    git push @args
}

function gl {
    git pull @args
}

function Invoke-ForgitOrGit {
    param(
        [Parameter(Mandatory = $true)]
        [string[]]$ForgitNames,
        [Parameter(Mandatory = $true)]
        [scriptblock]$GitFallback
    )

    foreach ($name in $ForgitNames) {
        if (Get-Command $name -ErrorAction SilentlyContinue) {
            & $name @args
            return
        }
    }

    & $GitFallback
}

$forgitMode = if ([string]::IsNullOrEmpty($env:OOODNAKOV_FORGIT_ALIAS_MODE)) { "plain" } else { $env:OOODNAKOV_FORGIT_ALIAS_MODE }

# Probing "forgit*" costs a full PATH scan (~30ms). The wrappers below already
# fall back to plain git when a forgit command is missing, so the probe moves
# to first use instead of blocking startup.
if ($forgitMode -eq "forgit") {
    function gd {
        Invoke-ForgitOrGit -ForgitNames @("forgit_diff") -GitFallback { git diff @args }
    }

    function gco {
        Invoke-ForgitOrGit -ForgitNames @("forgit_checkout") -GitFallback { git checkout @args }
    }

    function glo {
        Invoke-ForgitOrGit -ForgitNames @("forgit_log", "forgit") -GitFallback { git log --oneline --graph --decorate --all @args }
    }
} else {
    function gd {
        git diff @args
    }

    function gco {
        git checkout @args
    }

    function glo {
        git log --oneline --graph --decorate --all @args
    }
}

function Test-Command {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Name
    )

    return [bool](Get-Command $Name -ErrorAction SilentlyContinue)
}

function Invoke-EzaOrGetChildItem {
    param(
        [string[]]$EzaArguments = @(),
        [string[]]$Path = @(),
        [switch]$SortByModified
    )

    if (Test-Command "eza") {
        eza @EzaArguments @Path
        return
    }

    $paths = if ($Path.Count -gt 0) { $Path } else { @(".") }
    $items = Get-ChildItem -Force -Path $paths
    if ($SortByModified) {
        $items = $items | Sort-Object LastWriteTime -Descending
    }
    $items
}

function l {
    param([string[]]$Path)
    Invoke-EzaOrGetChildItem -EzaArguments @("-la", "--git", "--color-scale", "all", "-g", "--smart-group", "--icons", "always") -Path $Path
}

function a {
    param([string[]]$Path)
    Invoke-EzaOrGetChildItem -EzaArguments @("-la", "--git", "--color-scale", "all", "-g", "--smart-group", "--icons", "always") -Path $Path
}

function aa {
    param([string[]]$Path)
    Invoke-EzaOrGetChildItem -EzaArguments @("-la", "--git", "--color-scale", "all", "-g", "--smart-group", "--icons", "always", "-s", "modified", "-r") -Path $Path -SortByModified
}

function e {
    exit
}

function myip {
    if (Test-Command "curl") {
        curl "https://wtfismyip.com/text"
        return
    }

    Invoke-RestMethod -Uri "https://wtfismyip.com/text"
}

function we {
    if (Test-Command "curl") {
        curl "https://wttr.in/"
        return
    }

    Invoke-RestMethod -Uri "https://wttr.in/"
}

function cheat {
    param(
        [Parameter(Position = 0)]
        [string]$Topic,
        [Parameter(Position = 1)]
        [string]$Subject,
        [Parameter(ValueFromRemainingArguments = $true)]
        [string[]]$Query = @()
    )

    if (-not $Topic) {
        Write-Error "Usage: cheat <topic> [subject] [query terms...]"
        return
    }

    $queryTail = if ($Query.Count -gt 0) { "+" + (($Query | Where-Object { $_ }) -join "+") } else { "" }
    $path = if ($Subject) { "$Topic/$Subject$queryTail" } else { $Topic }

    Invoke-RestMethod -Uri "https://cheat.sh/$path"
}

function ipgeo {
    param(
        [Parameter(Position = 0)]
        [string]$IpAddress
    )

    $ip = if ($IpAddress) { $IpAddress } else { (myip).ToString().Trim() }
    Invoke-RestMethod -Uri "https://api.db-ip.com/v2/free/$ip"
}

# Automatic Python Virtual Environment Activation (Port of auto-uv-env features)
function Get-OoodnakovAutoUvEnvMode {
    if ($env:OOODNAKOV_AUTO_UV_ENV_MODE -in @("disabled", "existing", "enabled", "quiet")) {
        return $env:OOODNAKOV_AUTO_UV_ENV_MODE
    }

    if ($env:AUTO_UV_ENV_QUIET -eq "1") {
        return "quiet"
    }

    return "existing"
}

function Test-OoodnakovAutoUvEnvQuiet {
    return (Get-OoodnakovAutoUvEnvMode) -eq "quiet"
}

function Clear-OoodnakovManagedVenv {
    param(
        [bool]$ShowMessage = $true
    )

    $wasUv = $global:__last_venv_was_uv
    if ($global:__managed_venv -and $env:VIRTUAL_ENV -eq $global:__managed_venv) {
        if (Get-Command deactivate -ErrorAction SilentlyContinue) {
            deactivate
        } else {
            Remove-Item Env:VIRTUAL_ENV -ErrorAction SilentlyContinue
        }

        if ($ShowMessage -and -not (Test-OoodnakovAutoUvEnvQuiet) -and (Test-InteractiveConsoleHost)) {
            $downArrow = "$([char]0x2B07)$([char]0xFE0F)"
            $msg = if ($wasUv) { "$downArrow  Deactivated UV environment" } else { "$downArrow  Deactivated environment" }
            Write-Host $msg -ForegroundColor Gray
        }
    }

    $global:__managed_venv = $null
    $global:__last_venv_was_uv = $false
    # Drop the per-cwd project scan result so the next prompt rescans from disk.
    $global:__venv_scan_cache = $null
}

function Update-Venv {
    $mode = Get-OoodnakovAutoUvEnvMode

    if ($mode -eq "disabled") {
        Clear-OoodnakovManagedVenv -ShowMessage:$false
        return
    }

    # 1. Manual Override Protection: If user activated something manually, don't touch it
    if ($env:VIRTUAL_ENV -and $global:__managed_venv -and $env:VIRTUAL_ENV -ne $global:__managed_venv) {
        return
    }

    if ($global:__managed_venv -and $env:VIRTUAL_ENV -eq $global:__managed_venv -and -not [System.IO.Directory]::Exists($global:__managed_venv)) {
        Clear-OoodnakovManagedVenv
    }

    # Use PowerShell's location rather than the process working directory: Set-Location
    # and Push-Location do not reliably sync the process cwd, which previously made the
    # walk and the scan cache disagree with where the user actually is.
    $cwd = (Get-Location).Path

    # The walk below is cached as a snapshot of the whole chain the walk visits:
    # every directory from cwd up to and including the one that stopped it (a
    # directory holding a marker, or the filesystem root when nothing was found).
    # A hit is only taken when every marker in that cached chain still matches the
    # filesystem, checked with File.Exists alone so validation never builds
    # DirectoryInfo objects; a mismatch (marker created or removed anywhere in the
    # chain) replaces the cache with a fresh walk. Markers above the stop directory
    # cannot change the result because the walk stops before reaching them, so
    # they are deliberately not part of the comparison. The prompt wrapper calls
    # Update-Venv right after the cd wrapper does, so an unchanged chain means the
    # second call skips the walk entirely.
    $scanCache = $global:__venv_scan_cache
    $chain = $null
    if ($scanCache -and $scanCache.Cwd -eq $cwd) {
        $cachedChain = $scanCache.Chain
        $probe = $cwd
        $valid = $true
        foreach ($entry in $cachedChain) {
            if (-not $probe -or $probe -ne $entry.Dir) {
                $valid = $false
                break
            }
            $probeHasIgnore = [System.IO.File]::Exists([System.IO.Path]::Combine($probe, ".auto-uv-env-ignore"))
            $probeHasPyproject = [System.IO.File]::Exists([System.IO.Path]::Combine($probe, "pyproject.toml"))
            if ($probeHasIgnore -ne $entry.HasIgnore -or $probeHasPyproject -ne $entry.HasPyproject) {
                $valid = $false
                break
            }
            $probe = [System.IO.Path]::GetDirectoryName($probe)
        }
        # A chain shorter than the walk's real one can only happen when a marker
        # inside it flips, which the per-entry comparison above already catches.
        if ($valid) {
            $chain = $cachedChain
        }
    }

    if ($chain) {
        $projectRoot = $scanCache.ProjectRoot
        $ignoreFound = $scanCache.IgnoreFound
    } else {
        $projectRoot = $null
        $ignoreFound = $false
        $chain = [System.Collections.Generic.List[object]]::new()
        $current = [System.IO.DirectoryInfo]::new($cwd)

        # 2. Recursive Search with .auto-uv-env-ignore support
        while ($current) {
            $hasIgnore = [System.IO.File]::Exists([System.IO.Path]::Combine($current.FullName, ".auto-uv-env-ignore"))
            $hasPyproject = [System.IO.File]::Exists([System.IO.Path]::Combine($current.FullName, "pyproject.toml"))
            $chain.Add(@{ Dir = $current.FullName; HasIgnore = $hasIgnore; HasPyproject = $hasPyproject })
            if ($hasIgnore) {
                $ignoreFound = $true
                break
            }
            if ($hasPyproject) {
                $projectRoot = $current.FullName
                break
            }
            $current = $current.Parent
        }

        $global:__venv_scan_cache = @{
            Cwd         = $cwd
            ProjectRoot = $projectRoot
            IgnoreFound = $ignoreFound
            Chain       = $chain
        }
    }

    if ($projectRoot -and -not $ignoreFound) {
        $venvPath = [System.IO.Path]::Combine($projectRoot, ".venv")
        $venvFullName = if ([System.IO.Directory]::Exists($venvPath)) {
            [System.IO.DirectoryInfo]::new($venvPath).FullName
        } elseif ([System.IO.File]::Exists($venvPath)) {
            [System.IO.FileInfo]::new($venvPath).FullName
        } else {
            $null
        }

        if ($global:__managed_venv -and $env:VIRTUAL_ENV -eq $global:__managed_venv -and (-not $venvFullName -or $global:__managed_venv -ne $venvFullName)) {
            Clear-OoodnakovManagedVenv
        }

        # 3. Auto-Creation: enabled and quiet modes create missing .venv directories using uv.
        # Existing mode is default: activate only when the project already has .venv.
        if (-not $venvFullName) {
            if ($mode -eq "existing") {
                return
            }

            if (Get-Command uv -ErrorAction SilentlyContinue) {
                if (-not (Test-OoodnakovAutoUvEnvQuiet) -and (Test-InteractiveConsoleHost)) {
                    $hammer = [char]::ConvertFromUtf32(0x1F528)
                    Write-Host "$hammer No .venv found. Creating one with uv..." -ForegroundColor Gray
                }
                & uv venv --quiet
                $venvFullName = [System.IO.DirectoryInfo]::new($venvPath).FullName
            } else {
                return
            }
        }

        if ($env:VIRTUAL_ENV -ne $venvFullName) {
            # Detect if it's a UV project for the message
            $isUv = $false
            $content = Get-Content (Join-Path $projectRoot "pyproject.toml") -Raw -ErrorAction SilentlyContinue
            if ($content -and ($content -match "\[tool\.uv\]")) { $isUv = $true }

            # Robust version detection
            $version = "Unknown"
            $cfg = Join-Path $venvFullName "pyvenv.cfg"
            if ([System.IO.File]::Exists($cfg)) {
                $cfgContent = Get-Content $cfg -ErrorAction SilentlyContinue
                $vLine = $cfgContent | Where-Object { $_ -match "^version(_info)?\s*=" } | Select-Object -First 1
                if ($vLine -and ($vLine -match "=\s*([\d\.]+)")) { $version = $matches[1] }
            }

            if ($version -eq "Unknown") {
                foreach ($relativePython in @("Scripts\python.exe", "bin/python")) {
                    $pyExe = Join-Path $venvFullName $relativePython
                    if (Test-Path -LiteralPath $pyExe) {
                        $vInfo = & $pyExe --version 2>&1
                        if ($vInfo -match "([\d\.]+)") { $version = $matches[1] }
                        break
                    }
                }
            }

            $activateScript = Join-Path $venvFullName "Scripts\Activate.ps1"
            if (-not (Test-Path -LiteralPath $activateScript)) {
                $activateScript = Join-Path $venvFullName "bin/Activate.ps1"
            }
            if (-not (Test-Path -LiteralPath $activateScript)) {
                return
            }

            . $activateScript
            $global:__managed_venv = $env:VIRTUAL_ENV
            $global:__last_venv_was_uv = $isUv

            if (-not (Test-OoodnakovAutoUvEnvQuiet) -and (Test-InteractiveConsoleHost)) {
                $rocket = [char]::ConvertFromUtf32(0x1F680)
                if ($isUv) { Write-Host "$rocket UV environment activated (Python $version)" -ForegroundColor Cyan }
                else { Write-Host "$rocket Environment activated (Python $version)" -ForegroundColor Green }
            }
        }
    } elseif ($global:__managed_venv -and $env:VIRTUAL_ENV -eq $global:__managed_venv) {
        # 4. Managed Deactivation: Only deactivate if we were the ones who activated it
        Clear-OoodnakovManagedVenv
    }
}

# Attach to Set-Location
function Set-Location-With-Venv {
    # If no arguments provided, default to HOME like standard cd
    if ($args.Count -eq 0) {
        Microsoft.PowerShell.Management\Set-Location $HOME
    } else {
        Microsoft.PowerShell.Management\Set-Location @args
    }
    Update-Venv
}

Set-Alias cd Set-Location-With-Venv -Option AllScope -Force
Set-Alias sl Set-Location-With-Venv -Option AllScope -Force

# Initial check
Update-Venv

# Import the Chocolatey Profile that contains the necessary code to enable
# tab-completions to function for `choco`.
# Be aware that if you are missing these lines from your profile, tab completion
# for `choco` will not function.
# See https://ch0.co/tab-completion for details.
# Resolve the Chocolatey root: the standard env var, or the directory holding
# the choco executable (portable installs, e.g. UniGetUI's, do not set it).
$ChocolateyRoot = $env:ChocolateyInstall
if (-not $ChocolateyRoot) {
    $ChocolateyCommand = Get-Command choco -CommandType Application -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if ($ChocolateyCommand) {
        $ChocolateyRoot = Split-Path -Parent (Split-Path -Parent $ChocolateyCommand.Source)
    }
}
$ChocolateyProfile = if ($ChocolateyRoot) {
    Join-Path $ChocolateyRoot 'helpers\chocolateyProfile.psm1'
}
if ((Test-InteractiveConsoleHost) -and $ChocolateyProfile -and (Test-Path -LiteralPath $ChocolateyProfile)) {
  Import-Module $ChocolateyProfile
}

# DO NOT MODIFY -- coreutils -- 60b36fc6-2d59-49df-be51-28dd2f4c3c9a
# vvvvvvvvvvvvvvvvvvvvvvvvvvvvvvvvvvvvvvvvvvvvvvvvvvvvvvvvvvvvvvvv
# Inlining the template into the profile shaves off ~10ms (25%).
$script:__COREUTILS__ = [System.Collections.Generic.HashSet[string]]::new(
    [string[]]@('arch','b2sum','base32','base64','basename','basenc','cat','cksum','comm','cp','csplit','cut','date','df','dirname','du','echo','env','expr','factor','false','find','fmt','fold','grep','head','hostname','join','la','link','ln','ls','md5sum','mkdir','mktemp','mv','nl','nproc','numfmt','od','paste','pathchk','pr','printenv','printf','ptx','pwd','readlink','realpath','rm','rmdir','seq','sha1sum','sha224sum','sha256sum','sha384sum','sha512sum','shuf','sleep','sort','split','stat','sum','tac','tail','tee','test','touch','tr','true','truncate','tsort','unexpand','uniq','unlink','uptime','wc','xargs','yes'),
    [System.StringComparer]::OrdinalIgnoreCase
)

$script:__COREUTILS_FAST_SKIP__ = [regex]::new(
    '\b(?:' + ($script:__COREUTILS__ -join '|') + ')\b',
    [System.Text.RegularExpressions.RegexOptions]::Compiled -bor `
        [System.Text.RegularExpressions.RegexOptions]::IgnoreCase
)

# Casting the scriptblock to Func<Ast,bool> once and reusing it avoids the
# per-FindAll scriptblock-to-delegate wrapping overhead (~1.7x faster).
$script:__COREUTILS_CMD_PREDICATE__ = [System.Func[System.Management.Automation.Language.Ast, bool]] {
    param($n) $n -is [System.Management.Automation.Language.CommandAst]
}

$script:__COREUTILS_ARG_SPECIAL__ = [char[]] @("'", '"', '`', '$')

# Wrap arguments into quotes. By being a function we can properly handle $variables.
# As per MSVCRT, any `\` before `"` must be doubled to escape them.
function global:__coreutils_q {
    param($s)
    '"' + (([string]$s) -replace '(\\*)"', '$1$1\"' -replace '(\\+)$', '$1$1') + '"'
}

# PowerShell tokenizes `*"a"*` as [BareWord] instead of the expected [DoubleQuoted, BareWord, DoubleQuoted].
# To work around that we use... regex. Group 1 = 'single', 2 = "double", 3 = `escape, 4 = bare run.
$script:__COREUTILS_ARG_RX__ = [regex]::new(
    "'((?:[^']|'')*)'|""((?:[^""``]|""""|``.)*)""|``(.)|([^'""``]+)",
    [System.Text.RegularExpressions.RegexOptions]::Compiled
)
$script:__COREUTILS_ARG_EVAL__ = [System.Text.RegularExpressions.MatchEvaluator] {
    param($m)
    if ($m.Groups[1].Success) {
        # Single-quoted: literal. PS '' -> ', then MSVCRT-quote.
        $body = $m.Groups[1].Value.Replace("''", "'")
        if ($body -match '^(.*?)(\\+)$') {
            return '"' + ($matches[1] -replace '(\\*)"', '$1$1\"') + '"' + $matches[2]
        }
        return '"' + ($body -replace '(\\*)"', '$1$1\"') + '"'
    }
    if ($m.Groups[2].Success) {
        # Double-quoted: collapse PS quote-escapes to raw " / ', let ExpandString
        # resolve `n / `t / $var, then MSVCRT-quote.
        $body = $m.Groups[2].Value.
        Replace('`"', '"').
        Replace("``'", "'").
        Replace('""', '"')
        $body = $ExecutionContext.InvokeCommand.ExpandString($body)
        if ($body -match '^(.*?)(\\+)$') {
            return '"' + ($matches[1] -replace '(\\*)"', '$1$1\"') + '"' + $matches[2]
        }
        return '"' + ($body -replace '(\\*)"', '$1$1\"') + '"'
    }
    if ($m.Groups[3].Success) {
        # Backtick-escaped char outside a string: " -> \"; everything else
        # becomes a one-char quoted region so glob metas stay literal.
        $c = $m.Groups[3].Value
        if ($c -eq '"') {
            return '\"'
        }
        return '"' + $c + '"'
    }
    # Bare run: passed through unquoted so coreutils can glob it; expand $vars.
    return $ExecutionContext.InvokeCommand.ExpandString($m.Groups[4].Value)
}

# 0: not tested, 1: coreutils not installed, 2: coreutils installed.
$script:__COREUTILS_CMD_DIR_TEST__ = 0

# PSConsoleHostReadLine override that rewrites coreutils command names to their
# .cmd equivalents after PSReadLine returns (history keeps the original).
#
# Why .cmd over .exe: PSNativeCommandArgumentPassing = 'Windows' results in a behavior
# where passing bare quotes to CreateProcess() is impossible. This prevents us from
# passing "*" as "*" to coreutils and instead will be given as a bare *.
# This causes it to treat it as a glob pattern. "*.cmd" files however are automatically
# treated as PSNativeCommandArgumentPassing = 'Legacy', which preserves quotes.
# It is the only possible workaround and the only way coreutils can work at all.
function PSConsoleHostReadLine {
    [System.Diagnostics.DebuggerHidden()]
    param()

    $lastRunStatus = $?
    Microsoft.PowerShell.Core\Set-StrictMode -Off
    $line = [Microsoft.PowerShell.PSConsoleReadLine]::ReadLine($host.Runspace, $ExecutionContext, $lastRunStatus)

    # If the line contains no coreutils name, we don't need to parse the AST at all.
    if (-not $script:__COREUTILS_FAST_SKIP__.IsMatch($line)) {
        return $line
    }

    # Roamed/synced profiles can load this snippet on machines where coreutils is not installed.
    # Test for the existence of the command directory once and remember the result.
    if ($script:__COREUTILS_CMD_DIR_TEST__ -eq 0) {
        $script:__COREUTILS_CMD_DIR_TEST__ = 1
        if (Test-Path -LiteralPath 'C:\Program Files\coreutils\cmd\' -PathType Container -ErrorAction Ignore) {
            $script:__COREUTILS_CMD_DIR_TEST__ = 2
        }
    }
    if ($script:__COREUTILS_CMD_DIR_TEST__ -ne 2) {
        return $line
    }

    $ast = [System.Management.Automation.Language.Parser]::ParseInput($line, [ref]$null, [ref]$null)
    $commands = $ast.FindAll($script:__COREUTILS_CMD_PREDICATE__, $true)

    # Process right-to-left so earlier offsets stay valid after each splice.
    # In-place reverse beats Sort-Object for the typical 1-command line.
    if ($commands.Count -gt 1) {
        $commands = [System.Collections.Generic.List[object]]::new($commands)
        $commands.Reverse()
    }

    foreach ($cmd in $commands) {
        $name = $cmd.GetCommandName()
        if (!$name) {
            continue
        }

        $baseName = $name
        if ($name.EndsWith('.exe') -or $name.EndsWith('.cmd')) {
            $baseName = $name.Substring(0, $name.Length - 4)
        }
        if (!$script:__COREUTILS__.Contains($baseName)) {
            continue
        }

        # ls/la get colour + listing flags injected; la also rewrites to ls.
        $cmdElement = $cmd.CommandElements[0]
        $start = $cmdElement.Extent.StartOffset
        $end = $cmdElement.Extent.EndOffset
        $replacement = "& 'C:\Program Files\coreutils\cmd\"

        switch ($baseName) {
            'la' { $replacement += "ls.cmd' --color=auto -AFhl" }
            'ls' { $replacement += "ls.cmd' --color=auto" }
            default { $replacement += "$baseName.cmd'" }
        }

        # Walk command elements, merging adjacent ones whose extents touch
        # (e.g. `'a'*` parses as [SingleQuoted, BareWord] but is one shell word).
        # The inverse case `*'a'*` parses as a single BareWord whose text
        # contains the embedded quotes, which is why AST-only analysis
        # isn't enough and we still need to re-tokenize the source span.
        $argsStart = $end
        $argsEnd = $cmd.Extent.EndOffset
        $rewrittenArgs = ''
        $elements = $cmd.CommandElements
        $count = $elements.Count
        $i = 1
        while ($i -lt $count) {
            $first = $elements[$i]
            $wordStart = $first.Extent.StartOffset
            $wordEnd = $first.Extent.EndOffset
            $merged = $false
            while ($i + 1 -lt $count -and $elements[$i + 1].Extent.StartOffset -eq $wordEnd) {
                $i++
                $wordEnd = $elements[$i].Extent.EndOffset
                $merged = $true
            }
            $source = $line.Substring($wordStart, $wordEnd - $wordStart)
            $rewrittenArgs += $line.Substring($argsStart, $wordStart - $argsStart)
            $argsStart = $wordEnd
            # IndexOfAny beats running the regex per arg.
            if ($source.IndexOfAny($script:__COREUTILS_ARG_SPECIAL__) -lt 0) {
                $rewrittenArgs += $source
                $i++
                continue
            }
            # A single un-merged PS expression that needs $var resolution
            # (bare $var, "...$var...", $x.Member, $($expr), etc.).
            # Defer evaluation to runtime so the value reaches coreutils as a literal arg.
            # This matches POSIX behaviour where variable expansions don't result in globbing.
            if (-not $merged -and
                ($first -is [System.Management.Automation.Language.VariableExpressionAst] -or
                $first -is [System.Management.Automation.Language.ExpandableStringExpressionAst] -or
                $first -is [System.Management.Automation.Language.MemberExpressionAst])) {
                $rewrittenArgs += '(__coreutils_q ' + $source + ')'
                $i++
                continue
            }
            # Slow path: re-tokenise and re-emit as MSVCRT-style quoting,
            # then wrap in PS single quotes so PS hands the body verbatim.
            $windowsQuoted = $script:__COREUTILS_ARG_RX__.Replace($source, $script:__COREUTILS_ARG_EVAL__)
            $rewrittenArgs += "'" + $windowsQuoted.Replace("'", "''") + "'"
            $i++
        }
        $rewrittenArgs += $line.Substring($argsStart, $argsEnd - $argsStart)

        $line = $line.Substring(0, $start) + $replacement + $rewrittenArgs + $line.Substring($argsEnd)
    }

    return $line
}
# ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
# DO NOT MODIFY -- coreutils -- 60b36fc6-2d59-49df-be51-28dd2f4c3c9a

# ssh-forward helper (PowerShell port of the zsh ssh-forward function).
$OoodnakovSshForward = Join-Path $ConfigRoot "bin/ssh-forward.ps1"
if (Test-Path -LiteralPath $OoodnakovSshForward) {
    . $OoodnakovSshForward
}
Remove-Variable OoodnakovSshForward -ErrorAction SilentlyContinue

# >>> tern-orchestration omp >>>
function global:omp {
    if ($env:TERN_PANE -and $env:TERN_ORCH_CLI -and $env:TERN_ORCH_TSP_WRAPPED -ne '1' -and $env:TERN_TSP -ne '0' -and $env:PI_TUI_NATIVE -ne '0') {
        $shim = Join-Path (Split-Path (Split-Path $env:TERN_ORCH_CLI -Parent) -Parent) 'shims\omp.cmd'
        if (Test-Path -LiteralPath $shim) {
            if (($args -contains '') -or ($args -match '["&|<>^()%!\r\n]') -or ($args -match '\s.*\\$')) {
                [string[]]$shimArgs = $args -creplace '[^a-zA-Z0-9_=-]', '@' -replace '^$', '@'
                $previous = $env:TERN_ORCH_OMP_ARGS
                try {
                    $env:TERN_ORCH_OMP_ARGS = ConvertTo-Json -InputObject ([string[]]$args) -Compress
                    & $shim @shimArgs
                } finally {
                    $env:TERN_ORCH_OMP_ARGS = $previous
                }
            } else {
                & $shim @args
            }
            return
        }
    }
    $exe = Get-Command omp.exe -CommandType Application -All -ErrorAction Stop | Where-Object { $_.Source -notlike '*\shims\omp*' } | Select-Object -First 1
    if ($PSVersionTable.PSVersion -lt [version]'7.3' -or $PSNativeCommandArgumentPassing -eq 'Legacy') {
        [string[]]$nativeArgs = $args -replace '(\\*)"', '$1$1\"' -replace '^$', '""'
        & $exe.Source @nativeArgs
    } else {
        & $exe.Source @args
    }
}
# <<< tern-orchestration omp <<<
