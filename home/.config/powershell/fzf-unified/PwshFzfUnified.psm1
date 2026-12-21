#Requires -Version 7.0

# Self-contained fzf integration for PowerShell, mirroring the zsh-fzf-unified
# plugin. No external modules are imported and nothing is installed from the
# network; every feature is driven through the fzf binary on PATH.

$script:ModuleRoot = $PSScriptRoot

$script:Settings = @{
    HistoryHeight    = '~10'
    PickerHeight     = '~40%'
    HistoryExtraArgs = if ($env:FZF_UNIFIED_HISTORY_EXTRA_ARGS) { $env:FZF_UNIFIED_HISTORY_EXTRA_ARGS } else { '' }
    PreviewWindow    = 'right,60%,border-left'
}

$script:TransientPromptHandler = $null
$script:RegisteredBindings = @{}

# ---------------------------------------------------------------------------
# fzf discovery and process plumbing
# ---------------------------------------------------------------------------

function Get-FzfUnifiedFzfPath {
    [CmdletBinding()]
    param()

    $command = $ExecutionContext.InvokeCommand.GetCommand('fzf', [System.Management.Automation.CommandTypes]::Application)
    if ($null -eq $command) {
        return $null
    }
    if ($command.Source) {
        return [string]$command.Source
    }
    return $null
}

function Get-FzfUnifiedShellCommand {
    [CmdletBinding()]
    param()

    # fzf splits --with-shell on whitespace and does NOT honor quotes: passing
    # "C:\Program Files\PowerShell\7\pwsh.exe" makes it exec "C:\Program".
    # The command name on PATH has no spaces and resolves the same binary.
    return 'pwsh -NoProfile -NonInteractive -Command'
}

function Get-FzfUnifiedDefaultArguments {
    [CmdletBinding()]
    param()

    return @(
        '--info'
        'inline'
        '--border'
        '--pointer'
        '▍'
        '--marker'
        '▍'
        '--height=~40%'
        '--clear'
        '--with-shell'
        (Get-FzfUnifiedShellCommand)
    )
}

function Get-FzfUnifiedPreviewPath {
    [CmdletBinding()]
    param()

    return (Join-Path $script:ModuleRoot 'fzf-unified-preview.ps1')
}

function Get-FzfUnifiedPreviewCommand {
    [CmdletBinding()]
    param()

    $escaped = (Get-FzfUnifiedPreviewPath) -replace "'", "''"
    return "& '$escaped'"
}

function ConvertTo-FzfUnifiedForwardSlashPath {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)]
        [string]$Path
    )

    if ($IsWindows) {
        return $Path.Replace('\', '/')
    }
    return $Path
}

function ConvertTo-FzfUnifiedQuotedPath {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)]
        [string]$Path
    )

    $Path = ConvertTo-FzfUnifiedForwardSlashPath -Path $Path
    if ($Path -match '[\s"''`$;&|(){}<>@#,]') {
        return "'" + ($Path -replace "'", "''") + "'"
    }
    return $Path
}

function ConvertTo-FzfUnifiedCompletionText {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)]
        [string]$Text
    )

    $raw = $Text
    if ($raw.Length -ge 2 -and $raw.StartsWith("'") -and $raw.EndsWith("'")) {
        $raw = $raw.Substring(1, $raw.Length - 2).Replace("''", "'")
    }
    return ConvertTo-FzfUnifiedQuotedPath -Path $raw
}

function Invoke-FzfUnifiedProcessCore {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)]
        [string[]]$Arguments,
        [AllowNull()]
        [AllowEmptyCollection()]
        [string[]]$InputLines,
        [switch]$NullDelimited,
        [switch]$NoRedirectInput
    )

    $executable = Get-FzfUnifiedFzfPath
    if ([string]::IsNullOrEmpty($executable)) {
        throw 'fzf was not found on PATH.'
    }

    $startInfo = [System.Diagnostics.ProcessStartInfo]::new()
    $startInfo.FileName = $executable
    foreach ($argument in $Arguments) {
        $startInfo.ArgumentList.Add([string]$argument)
    }
    $startInfo.UseShellExecute = $false
    $startInfo.RedirectStandardInput = -not $NoRedirectInput
    $startInfo.RedirectStandardOutput = $true
    $startInfo.StandardOutputEncoding = [System.Text.UTF8Encoding]::new($false)
    if (-not $NoRedirectInput) {
        $startInfo.StandardInputEncoding = [System.Text.UTF8Encoding]::new($false)
    }
    try {
        if ((Get-Location).Provider.Name -eq 'FileSystem') {
            $startInfo.WorkingDirectory = (Get-Location).ProviderPath
        }
    } catch {
        # Keep the inherited working directory when the current location is virtual.
    }

    $output = [System.Collections.Generic.List[string]]::new()
    $process = [System.Diagnostics.Process]::new()
    $process.StartInfo = $startInfo

    $exitCode = 1
    try {
        [void]$process.Start()

        # Drain stdout on a .NET task instead of a PowerShell event handler:
        # OutputDataReceived fires on a thread without a runspace, which makes
        # a scriptblock delegate fail. ReadToEndAsync runs entirely in .NET and
        # still captures every line in order.
        $outputTask = $process.StandardOutput.ReadToEndAsync()

        if (-not $NoRedirectInput) {
            $writer = $process.StandardInput
            try {
                if ($InputLines.Length) {
                    $separator = if ($NullDelimited) { "`0" } else { "`n" }
                    $writer.Write([string]::Join($separator, $InputLines))
                    $writer.Write($separator)
                }
            } catch [System.IO.IOException] {
                # The user can close fzf while we are still feeding the pipe.
                if (-not $process.WaitForExit(100)) { throw }
            } finally {
                try { $writer.Close() } catch [System.IO.IOException] {
                    if (-not $process.HasExited) { throw }
                }
            }
        }

        $outputText = $outputTask.GetAwaiter().GetResult()
        $process.WaitForExit()
        $exitCode = $process.ExitCode
    } finally {
        $process.Dispose()
    }

    $rawLines = [regex]::Split([string]$outputText, "`r?`n")
    for ($index = 0; $index -lt $rawLines.Length; $index++) {
        if ($index -eq $rawLines.Length - 1 -and $rawLines[$index] -eq '') {
            continue
        }
        $output.Add($rawLines[$index])
    }

    return [pscustomobject]@{
        ExitCode = $exitCode
        Lines    = $output.ToArray()
    }
}

function Invoke-FzfUnifiedProcess {
    [CmdletBinding()]
    param(
        [string[]]$Arguments,
        [AllowNull()]
        [AllowEmptyCollection()]
        [string[]]$InputLines,
        [switch]$NullDelimited,
        [string[]]$Expect
    )

    $effectiveArguments = @($Arguments)
    if ($null -ne $Expect -and $Expect.Count -gt 0) {
        $effectiveArguments += ('--expect=' + ($Expect -join ','))
    }

    return Invoke-FzfUnifiedProcessCore -Arguments $effectiveArguments -InputLines $InputLines -NullDelimited:$NullDelimited
}

# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

function Get-FzfUnifiedOption {
    [CmdletBinding()]
    param(
        [Parameter(Position = 0)]
        [string]$Name
    )

    if ([string]::IsNullOrEmpty($Name)) {
        return $script:Settings.Clone()
    }
    if ($script:Settings.ContainsKey($Name)) {
        return $script:Settings[$Name]
    }
    return $null
}

function Set-FzfUnifiedOption {
    [CmdletBinding(DefaultParameterSetName = 'NameValue')]
    param(
        [Parameter(ParameterSetName = 'NameValue', Mandatory, Position = 0)]
        [string]$Name,

        [Parameter(ParameterSetName = 'NameValue', Position = 1)]
        [AllowNull()]
        [object]$Value,

        [Parameter(ParameterSetName = 'Transient', Mandatory)]
        [scriptblock]$TransientPromptHandler
    )

    if ($PSCmdlet.ParameterSetName -eq 'Transient') {
        $script:TransientPromptHandler = $TransientPromptHandler
        return
    }

    $script:Settings[$Name] = $Value
}

# Collapse an oh-my-posh multiline prompt before fzf draws over it, then force
# a full prompt repaint afterwards. Without this, fzf's height window overwrites
# the prompt's upper lines and PSReadLine only repaints from the cursor line.
function Invoke-FzfUnifiedPromptPrepare {
    # oh-my-posh's Set-TransientPrompt repaints the collapsed prompt itself.
    # Do not call InvokePrompt here: the next render would expand it again
    # before fzf starts.
    if ($null -ne $script:TransientPromptHandler) {
        try {
            $null = & $script:TransientPromptHandler
        } catch {
            # Transient prompt collapse is cosmetic; the picker still runs.
        }
    }
}

function Get-FzfUnifiedPromptRow {
    param([int]$BeforePicker, [int]$AfterPicker, [int]$InputRows)

    # A height-limited fzf can scroll the terminal. PSReadLine still remembers
    # the old row, so explicitly re-anchor it only if the cursor moved up.
    if ($AfterPicker -ge $BeforePicker) { return $null }
    $extra = (Get-PSReadLineOption).ExtraPromptLineCount
    return [math]::Max(0, $AfterPicker - $InputRows - $extra)
}
function Get-FzfUnifiedPromptState {
    $beforePicker = -1
    $inputRows = 0
    try {
        if (-not [Console]::IsOutputRedirected) {
            $beforePicker = [Console]::CursorTop
            $buffer = ''
            $cursor = 0
            [Microsoft.PowerShell.PSConsoleReadLine]::GetBufferState([ref]$buffer, [ref]$cursor)
            if ($cursor -gt 0) {
                [Microsoft.PowerShell.PSConsoleReadLine]::SetCursorPosition(0)
                try {
                    $inputRows = $beforePicker - [Console]::CursorTop
                } finally {
                    [Microsoft.PowerShell.PSConsoleReadLine]::SetCursorPosition($cursor)
                }
            }
        }
    } catch {
        $beforePicker = -1
        $inputRows = 0
    }
    return [pscustomobject]@{
        BeforePicker = $beforePicker
        InputRows    = $inputRows
    }
}

function Invoke-FzfUnifiedPromptRestore {
    param([int]$BeforePicker = -1, [int]$InputRows = 0)

    $previousEncoding = [Console]::OutputEncoding
    try {
        [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
        $top = if ($BeforePicker -ge 0) {
            Get-FzfUnifiedPromptRow -BeforePicker $BeforePicker -AfterPicker ([Console]::CursorTop) -InputRows $InputRows
        }
        if ($null -ne $top) {
            [Microsoft.PowerShell.PSConsoleReadLine]::InvokePrompt($null, [int]$top)
        } else {
            [Microsoft.PowerShell.PSConsoleReadLine]::InvokePrompt()
        }
    } catch {
        # Prompt redraw is cosmetic.
    } finally {
        try {
            [Console]::OutputEncoding = $previousEncoding
        } catch {
            # Encoding restore is best effort.
        }
    }
}

# ---------------------------------------------------------------------------
# Colors
# ---------------------------------------------------------------------------

function Get-FzfUnifiedThemeColors {
    [CmdletBinding()]
    param()

    $colors = @{
        Event   = '33'
        Date    = '90'
        Time    = '36'
        Command = ''
    }

    switch ($env:OOOCONF_THEME) {
        'catppuccin' {
            $colors.Event = '38;5;111'
            $colors.Date = '38;5;145'
            $colors.Time = '38;5;117'
        }
        'gruvbox' {
            $colors.Event = '38;5;214'
            $colors.Date = '38;5;248'
            $colors.Time = '38;5;109'
        }
        'nord' {
            $colors.Event = '38;5;110'
            $colors.Date = '38;5;146'
            $colors.Time = '38;5;110'
        }
        'tokyonight' {
            $colors.Event = '38;5;111'
            $colors.Date = '38;5;146'
            $colors.Time = '38;5;117'
        }
        'noctalia' {
            $colors.Event = '38;5;141'
            $colors.Date = '38;5;146'
            $colors.Time = '38;5;117'
        }
    }

    if ($null -ne $env:FZF_UNIFIED_COLOR_EVENT) {
        $colors.Event = $env:FZF_UNIFIED_COLOR_EVENT
    }
    if ($null -ne $env:FZF_UNIFIED_COLOR_DATE) {
        $colors.Date = $env:FZF_UNIFIED_COLOR_DATE
    }
    if ($null -ne $env:FZF_UNIFIED_COLOR_TIME) {
        $colors.Time = $env:FZF_UNIFIED_COLOR_TIME
    }
    if ($null -ne $env:FZF_UNIFIED_COLOR_COMMAND) {
        $colors.Command = $env:FZF_UNIFIED_COLOR_COMMAND
    }

    return $colors
}

function Format-FzfUnifiedAnsiText {
    [CmdletBinding()]
    param(
        [string]$Text,
        [AllowNull()]
        [string]$Sgr
    )

    if ([string]::IsNullOrEmpty($Sgr)) {
        return $Text
    }
    $escape = [char]27
    return ('{0}[{1}m{2}{0}[0m' -f $escape, $Sgr, $Text)
}

# ---------------------------------------------------------------------------
# History
# ---------------------------------------------------------------------------

function Get-FzfUnifiedHistoryCommands {
    param([string[]]$Lines)

    $commands = [System.Collections.Generic.List[string]]::new()
    $buffer = $null

    if ($null -ne $Lines) {
        foreach ($line in $Lines) {
            if ($null -eq $line) {
                continue
            }
            if ($null -eq $buffer -and [string]::IsNullOrWhiteSpace($line)) {
                continue
            }
            if ($line.EndsWith('`')) {
                $piece = $line.Substring(0, $line.Length - 1)
                if ($null -eq $buffer) {
                    $buffer = $piece
                } else {
                    $buffer = $buffer + "`n" + $piece
                }
            } else {
                if ($null -eq $buffer) {
                    $buffer = $line
                } else {
                    $buffer = $buffer + "`n" + $line
                }
                $commands.Add($buffer)
                $buffer = $null
            }
        }
    }
    if ($null -ne $buffer) {
        $commands.Add($buffer)
    }

    $seen = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::Ordinal)
    $unique = [System.Collections.Generic.List[string]]::new()
    for ($index = $commands.Count - 1; $index -ge 0; $index--) {
        $command = $commands[$index]
        if ($seen.Add($command)) { $unique.Add($command) }
    }
    return ,$unique.ToArray()
}

function ConvertFrom-FzfUnifiedHistoryLines {
    [CmdletBinding()]
    param(
        [AllowNull()]
        [AllowEmptyCollection()]
        [string[]]$Lines,

        [AllowNull()]
        [hashtable]$TimestampByCommand
    )

    $rank = 0
    foreach ($command in (Get-FzfUnifiedHistoryCommands -Lines $Lines)) {
        $timestamp = $null
        if ($null -ne $TimestampByCommand -and $TimestampByCommand.ContainsKey($command)) {
            $timestamp = $TimestampByCommand[$command]
        }
        [pscustomobject]@{
            Rank      = ++$rank
            Command   = $command
            Timestamp = $timestamp
        }
    }
}

function Get-FzfUnifiedHistoryRowFormat {
    param([int]$RankWidth, [hashtable]$Colors)

    if ($null -eq $Colors) { $Colors = @{} }
    $width = [math]::Max(1, $RankWidth)
    $rank = Format-FzfUnifiedAnsiText -Text "{0,$width}" -Sgr $Colors['Event']
    $command = Format-FzfUnifiedAnsiText -Text '{1}' -Sgr $Colors['Command']
    return "$rank $command"
}

function Format-FzfUnifiedHistoryRow {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)]
        [object]$Entry,

        [int]$RankWidth = 1,

        [AllowNull()]
        [hashtable]$Colors
    )

    $format = Get-FzfUnifiedHistoryRowFormat -RankWidth $RankWidth -Colors $Colors
    return $format -f $Entry.Rank, $Entry.Command
}

function Invoke-FzfUnifiedHistory {
    [CmdletBinding()]
    param()

    $historyPath = $null
    try {
        $historyPath = (Get-PSReadLineOption).HistorySavePath
    } catch {
        $historyPath = $null
    }

    $historyLines = [System.Collections.Generic.List[string]]::new()
    if (-not [string]::IsNullOrEmpty($historyPath) -and (Test-Path -LiteralPath $historyPath)) {
        $stream = [System.IO.File]::Open(
            $historyPath,
            [System.IO.FileMode]::Open,
            [System.IO.FileAccess]::Read,
            [System.IO.FileShare]::ReadWrite -bor [System.IO.FileShare]::Delete
        )
        try {
            $reader = [System.IO.StreamReader]::new($stream, [System.Text.UTF8Encoding]::new($false), $true)
            try {
                while ($null -ne ($line = $reader.ReadLine())) {
                    $historyLines.Add($line)
                }
            } finally {
                $reader.Dispose()
            }
        } finally {
            $stream.Dispose()
        }
    }

    $commands = Get-FzfUnifiedHistoryCommands -Lines $historyLines.ToArray()
    if (-not $commands.Length) { return }
    $format = Get-FzfUnifiedHistoryRowFormat -RankWidth ($commands.Length.ToString().Length) -Colors (Get-FzfUnifiedThemeColors)
    $rows = [string[]]::new($commands.Length)
    for ($i = 0; $i -lt $commands.Length; $i++) {
        $rows[$i] = $format -f ($i + 1), $commands[$i]
    }

    # Prefill the picker with the current buffer, flattened to a single line,
    # matching the zsh widget's -q <BUFFER> behaviour.
    $query = ''
    try {
        $buffer = ''
        $cursor = 0
        [Microsoft.PowerShell.PSConsoleReadLine]::GetBufferState([ref]$buffer, [ref]$cursor)
        $query = $buffer -replace '\r?\n', ' '
    } catch {
        $query = ''
    }

    $arguments = @(Get-FzfUnifiedDefaultArguments)
    $arguments += '--read0'
    $arguments += '--ansi'
    $arguments += '--scheme=history'
    $arguments += '--no-sort'
    $arguments += '--exact'
    if (-not [string]::IsNullOrEmpty($query)) {
        $arguments += '--query', $query
    }
    $arguments += "--height=$($script:Settings['HistoryHeight'])"
    $arguments += '--expect=ctrl-y,enter'
    $extraArguments = [string]$script:Settings['HistoryExtraArgs']
    if (-not [string]::IsNullOrWhiteSpace($extraArguments)) {
        $arguments += @($extraArguments -split '\s+' | Where-Object { $_ })
    }

    Invoke-FzfUnifiedPromptPrepare
    $beforePicker = -1
    $inputRows = 0
    try {
        try {
            if (-not [Console]::IsOutputRedirected) {
                $beforePicker = [Console]::CursorTop
                if ($cursor -gt 0) {
                    # Let PSReadLine measure wrapped lines and wide characters.
                    [Microsoft.PowerShell.PSConsoleReadLine]::SetCursorPosition(0)
                    try {
                        $inputRows = $beforePicker - [Console]::CursorTop
                    } finally {
                        [Microsoft.PowerShell.PSConsoleReadLine]::SetCursorPosition($cursor)
                    }
                }
            }
        } catch {
            # Some hosts have no addressable console.
            $beforePicker = -1
        }
        $result = Invoke-FzfUnifiedProcess -Arguments $arguments -InputLines $rows -NullDelimited
    } finally {
        # Replace() moves the cursor, so restore first while the row is reliable.
        Invoke-FzfUnifiedPromptRestore -BeforePicker $beforePicker -InputRows $inputRows
    }

    if ($result.ExitCode -eq 0 -and $result.Lines.Count -gt 0) {
        $key = ([string]$result.Lines[0]).Trim()
        $selected = (@($result.Lines | Select-Object -Skip 1) -join "`n")

        if (-not [string]::IsNullOrEmpty($selected)) {
            $command = $selected

            # The picker prints the display row (rank, date, time, command)
            # with ANSI codes stripped. Ranks are unique, so the leading rank
            # is authoritative even if fzf rewrites whitespace in the row.
            if ($selected -match '^\s*(\d+)\s') {
                $rank = [int]$Matches[1]
                if ($rank -ge 1 -and $rank -le $commands.Length) {
                    $command = $commands[$rank - 1]
                }
            }

            switch ($key) {
                'ctrl-y' {
                    try {
                        Set-Clipboard -Value $command
                    } catch {
                        # Clipboard access is optional; never fail the picker for it.
                    }
                }
                'enter' {
                    try {
                        $buffer = ''
                        $cursor = 0
                        [Microsoft.PowerShell.PSConsoleReadLine]::GetBufferState([ref]$buffer, [ref]$cursor)
                        [Microsoft.PowerShell.PSConsoleReadLine]::Replace(0, $buffer.Length, $command)
                    } catch {
                        # PSReadLine is unavailable outside an interactive host.
                    }
                }
            }
        }
    }
}

# ---------------------------------------------------------------------------
# Files and directories
# ---------------------------------------------------------------------------

function Find-FzfUnifiedPathToken {
    [CmdletBinding()]
    param(
        [AllowNull()]
        [string]$Buffer,
        [int]$Cursor
    )

    if ($Cursor -le 0 -or [string]::IsNullOrWhiteSpace($Buffer)) { return $null }
    $prefix = $Buffer.Substring(0, [math]::Min($Cursor, $Buffer.Length))
    $match = [regex]::Match($prefix, '(?<token>[^\s]+)$')
    if (-not $match.Success) { return $null }
    $raw = $match.Value
    $token = $raw
    if ($token.Length -ge 2 -and (($token.StartsWith("'") -and $token.EndsWith("'")) -or ($token.StartsWith('"') -and $token.EndsWith('"')))) {
        $token = $token.Substring(1, $token.Length - 2)
    }
    if ([string]::IsNullOrEmpty($token)) { return $null }
    return [pscustomobject]@{
        Token  = $token
        Start  = $match.Index
        Length = $raw.Length
    }
}

function ConvertTo-FzfUnifiedPathToken {
    [CmdletBinding()]
    param(
        [AllowNull()]
        [string]$Buffer,
        [int]$Cursor
    )

    $found = Find-FzfUnifiedPathToken -Buffer $Buffer -Cursor $Cursor
    if ($null -eq $found) { return $null }

    # Only path-like tokens steer the picker: a bare word such as "bat" is a
    # command name, not a path filter, and must not prefilter the file list.
    $token = $found.Token
    if ($token -notmatch '[\\/]' -and $token -notin @('.', '..', '~')) { return $null }

    # Keep the separators as typed: picker rows are produced with forward
    # slashes, so rewriting '/' to '\' would make the query match nothing.
    return $token
}

function Get-FzfUnifiedPathQuery {
    [CmdletBinding()]
    param()

    try {
        $buffer = ''
        $cursor = 0
        [Microsoft.PowerShell.PSConsoleReadLine]::GetBufferState([ref]$buffer, [ref]$cursor)
    } catch {
        return $null
    }

    return ConvertTo-FzfUnifiedPathToken -Buffer $buffer -Cursor $cursor
}


function Expand-FzfUnifiedTilde {
    param([AllowNull()][string]$Path)

    if ([string]::IsNullOrEmpty($Path)) { return $Path }
    if ($Path -eq '~') { return $HOME }
    if ($Path.StartsWith('~/') -or $Path.StartsWith('~\')) {
        return (Join-Path $HOME $Path.Substring(2))
    }
    return $Path
}

function Resolve-FzfUnifiedWalkerRoot {
    param([string]$PathQuery)

    if ([string]::IsNullOrWhiteSpace($PathQuery)) { return $null }
    $candidate = (Expand-FzfUnifiedTilde -Path $PathQuery) -replace '/', '\'
    if ($candidate -notmatch '[\\/]') { return $null }

    $root = $candidate
    if (-not (Test-Path -LiteralPath $root -PathType Container)) {
        $root = Split-Path -Parent $candidate
    }
    if ([string]::IsNullOrWhiteSpace($root) -or -not (Test-Path -LiteralPath $root -PathType Container)) { return $null }

    $resolvedRoot = (Resolve-Path -LiteralPath $root).Path
    try {
        $current = (Get-Location).ProviderPath
        $relative = [System.IO.Path]::GetRelativePath($current, $resolvedRoot)
        if ($relative -eq '.') { return '.' }
        if ($relative -notmatch '^\.\.') { return $relative.Replace('\', '/') }
    } catch {
        # Keep an absolute root when the current provider is not a local filesystem.
    }
    return $resolvedRoot
}

function Get-FzfUnifiedScopedPickerInput {
    param([string]$WalkerRoot)

    if ([string]::IsNullOrWhiteSpace($WalkerRoot)) { return $null }
    $fd = $ExecutionContext.InvokeCommand.GetCommand('fd', [System.Management.Automation.CommandTypes]::Application)
    if ($null -eq $fd) { return $null }

    $common = @(
        '--base-directory', $WalkerRoot
        '--hidden'
        '--follow'
        '--exclude', '.git'
        '--exclude', 'node_modules'
        '--exclude', 'target'
        '--exclude', 'dist'
        '--exclude', 'build'
        '--path-separator', '/'
        '.'
    )
    $files = @(& $fd.Source '--type' 'f' @common 2>$null)
    $directories = @(& $fd.Source '--type' 'd' @common 2>$null)
    if ($LASTEXITCODE -ne 0 -and $files.Count -eq 0 -and $directories.Count -eq 0) { return $null }
    $prefix = ($WalkerRoot.TrimEnd([char[]]@('/', '\')) -replace '\\', '/')
    if ([string]::IsNullOrEmpty($prefix)) { $prefix = '.' }
    return [string[]]($files + $directories | ForEach-Object { "$prefix/$($_ -replace '^\./', '')" })
}

function Get-FzfUnifiedListingCommand {
    [CmdletBinding()]
    param()

    $fd = $ExecutionContext.InvokeCommand.GetCommand('fd', [System.Management.Automation.CommandTypes]::Application)
    if ($null -eq $fd -or [string]::IsNullOrEmpty($fd.Source)) { return $null }
    $exe = ($fd.Source -replace "'", "''")
    $parts = @(
        "& '$exe'"
        '--hidden'
        '--follow'
        '--exclude', '.git'
        '--exclude', 'node_modules'
        '--exclude', 'target'
        '--exclude', 'dist'
        '--exclude', 'build'
        '--exclude', 'AppData'
        '--path-separator', '/'
    )
    return ($parts -join ' ')
}

function Get-FzfUnifiedFileArguments {
    [CmdletBinding()]
    param(
        [AllowNull()]
        [string]$PathQuery,
        [AllowNull()]
        [string]$WalkerRoot,
        [AllowNull()]
        [string]$ListingCommand,
        [switch]$Scoped
    )

    $arguments = @(Get-FzfUnifiedDefaultArguments)
    $arguments += '--scheme=path'
    if ($PathQuery) { $arguments += '--query', $PathQuery }
    $arguments += "--height=$($script:Settings['PickerHeight'])"

    if ($Scoped) {
        # Scoped rows already carry '/', so the query stays as typed and the
        # walker must stay out: its rows would duplicate the same tree with '\'.
        return $arguments
    }

    if ($ListingCommand) {
        # fzf's built-in walker prints '\' on Windows; a reload command lets fd
        # stream the same tree asynchronously with '/' separators instead.
        # Input is still redirected (empty) so the walker stays disabled.
        $arguments += '--bind', "start:reload($ListingCommand)"
        return $arguments
    }

    # No fd: the walker is the only listing source; its rows use '\', so a '/'
    # query cannot match them and must be rewritten for this degraded path.
    $arguments += '--walker-skip=.git,node_modules,target,dist,build,AppData'
    if ($WalkerRoot) { $arguments += '--walker-root', $WalkerRoot }
    $queryIndex = [array]::IndexOf([array]$arguments, '--query')
    if ($queryIndex -ge 0 -and $queryIndex + 1 -lt $arguments.Count) {
        $arguments[$queryIndex + 1] = ([string]$arguments[$queryIndex + 1]).Replace('/', '\')
    }
    $arguments += '--walker=file,dir,hidden'
    return $arguments
}

function Invoke-FzfUnifiedFiles {
    [CmdletBinding()]
    param()

    # Pass fzf's temporary file, keeping arbitrary names out of the shell command.
    $preview = "$(Get-FzfUnifiedPreviewCommand) -SelectionFile {f}"

    $pathQuery = Get-FzfUnifiedPathQuery
    $walkerRoot = Resolve-FzfUnifiedWalkerRoot -PathQuery $pathQuery
    $walkerInput = Get-FzfUnifiedScopedPickerInput -WalkerRoot $walkerRoot
    $listingCommand = if ($walkerInput) { $null } else { Get-FzfUnifiedListingCommand }
    $arguments = @(Get-FzfUnifiedFileArguments -PathQuery $pathQuery -WalkerRoot $walkerRoot -ListingCommand $listingCommand -Scoped:([bool]$walkerInput))
    $arguments += '--preview', $preview
    $promptState = Get-FzfUnifiedPromptState
    Invoke-FzfUnifiedPromptPrepare
    try {
        if ($walkerInput) {
            $result = Invoke-FzfUnifiedProcessCore -Arguments $arguments -InputLines $walkerInput
        } elseif ($listingCommand) {
            # An empty redirected stdin keeps the walker off while start:reload
            # streams the same listing with '/'.
            $result = Invoke-FzfUnifiedProcessCore -Arguments $arguments -InputLines @()
        } else {
            $result = Invoke-FzfUnifiedProcessCore -Arguments $arguments -NoRedirectInput
        }
        if ($result.ExitCode -ne 0 -or $result.Lines.Count -eq 0) {
            return
        }

        $selection = [string]$result.Lines[0]
        if ([string]::IsNullOrEmpty($selection)) {
            return
        }

        $insertText = ConvertTo-FzfUnifiedQuotedPath -Path $selection
        try {
            $buffer = ''
            $cursor = 0
            [Microsoft.PowerShell.PSConsoleReadLine]::GetBufferState([ref]$buffer, [ref]$cursor)
            # Ctrl-T on a typed path token replaces that token; appending the
            # selection would duplicate the directory that was just searched.
            $token = Find-FzfUnifiedPathToken -Buffer $buffer -Cursor $cursor
            if ($null -ne $token -and $token.Token -match '[\\/]') {
                [Microsoft.PowerShell.PSConsoleReadLine]::Replace($token.Start, $token.Length, $insertText)
            } else {
                if ($cursor -lt $buffer.Length -and -not [char]::IsWhiteSpace($buffer[$cursor])) {
                    $insertText += ' '
                }
                [Microsoft.PowerShell.PSConsoleReadLine]::Insert($insertText)
            }
        } catch {
            # PSReadLine is unavailable outside an interactive host.
        }
    } finally {
        Invoke-FzfUnifiedPromptRestore -BeforePicker $promptState.BeforePicker -InputRows $promptState.InputRows
    }
}

function Invoke-FzfUnifiedDirectories {
    [CmdletBinding()]
    param()

    $preview = "$(Get-FzfUnifiedPreviewCommand) -SelectionFile {f}"

    $arguments = @(Get-FzfUnifiedDefaultArguments)
    $arguments += '--walker=dir,follow,hidden'
    $arguments += "--height=$($script:Settings['PickerHeight'])"
    $arguments += '--preview', $preview
    $arguments += '--preview-window', 'down,60%,border-top'
    $arguments += '--bind', 'ctrl-/:change-preview-window(down,60%,border-top|right,60%,border-left|hidden|)'

    Invoke-FzfUnifiedPromptPrepare
    try {
        $result = Invoke-FzfUnifiedProcessCore -Arguments $arguments -NoRedirectInput
        if ($result.ExitCode -ne 0 -or $result.Lines.Count -eq 0) {
            return
        }

        $selection = [string]$result.Lines[0]
        if ([string]::IsNullOrEmpty($selection)) {
            return
        }

        Set-Location -LiteralPath $selection
    } finally {
        Invoke-FzfUnifiedPromptRestore
    }
}

# ---------------------------------------------------------------------------
# Ripgrep
# ---------------------------------------------------------------------------

function Invoke-FzfUnifiedRipgrep {
    [CmdletBinding()]
    param()

    $buffer = ''
    $cursor = 0
    try {
        [Microsoft.PowerShell.PSConsoleReadLine]::GetBufferState([ref]$buffer, [ref]$cursor)
    } catch {
        $buffer = ''
    }

    $query = $buffer -replace '\r?\n', ' '
    # An empty pattern would enumerate every line in the entire tree.
    $reload = 'if ($env:FZF_QUERY) { rg --column --line-number --no-heading --color=always --smart-case --hidden --glob ''!.git/*'' -- $env:FZF_QUERY . }'
    $preview = "$(Get-FzfUnifiedPreviewCommand) -SelectionFile {f}"

    $arguments = @(Get-FzfUnifiedDefaultArguments)
    $arguments += '--disabled'
    $arguments += '--ansi'
    $arguments += '--query', $query
    $arguments += '--scheme=default'
    $arguments += '--prompt', 'rg> '
    $arguments += '--header', 'ENTER: insert editor command'
    $arguments += '--bind', "start:reload:$reload"
    $arguments += '--bind', "change:reload:$reload"
    $arguments += '--delimiter', ':'
    $arguments += '--preview', $preview
    $arguments += '--preview-window', 'up,60%,border-bottom'

    Invoke-FzfUnifiedPromptPrepare
    try {
        $result = Invoke-FzfUnifiedProcess -Arguments $arguments -InputLines @()
        if ($result.ExitCode -ne 0 -or $result.Lines.Count -eq 0) {
            return
        }

        $selection = [string]$result.Lines[0]
        if ([string]::IsNullOrEmpty($selection)) {
            return
        }

        if ($selection -notmatch '^(?<file>.+?):(?<line>\d+):\d+:') { return }
        $file = [string]$Matches['file']
        $lineNumber = [string]$Matches['line']

        $editor = 'code'
        if (-not [string]::IsNullOrWhiteSpace($env:FZF_UNIFIED_EDITOR)) {
            $editor = $env:FZF_UNIFIED_EDITOR
        } elseif (-not [string]::IsNullOrWhiteSpace($env:EDITOR)) {
            $editor = $env:EDITOR
        }

        $quotedFile = ConvertTo-FzfUnifiedQuotedPath -Path $file
        $editorCommand = "$editor $quotedFile +$lineNumber"

        try {
            [Microsoft.PowerShell.PSConsoleReadLine]::Replace(0, $buffer.Length, $editorCommand)
            [Microsoft.PowerShell.PSConsoleReadLine]::SetCursorPosition($editorCommand.Length)
        } catch {
            # PSReadLine is unavailable outside an interactive host.
        }
    } finally {
        Invoke-FzfUnifiedPromptRestore
    }
}

# ---------------------------------------------------------------------------
# Key bindings
# ---------------------------------------------------------------------------

function Register-FzfUnifiedKeyBindings {
    [CmdletBinding()]
    param()

    if ([string]::IsNullOrEmpty((Get-FzfUnifiedFzfPath))) {
        return
    }

    $bindings = [ordered]@{
        'Ctrl+r' = { Invoke-FzfUnifiedHistory }
        'Ctrl+t' = { Invoke-FzfUnifiedFiles }
        'Alt+c'  = { Invoke-FzfUnifiedDirectories }
        'Ctrl+g' = { Invoke-FzfUnifiedRipgrep }
        'UpArrow' = {
            try {
                $buffer = ''
                $cursor = 0
                [Microsoft.PowerShell.PSConsoleReadLine]::GetBufferState([ref]$buffer, [ref]$cursor)
                if ($buffer.Contains("`n")) {
                    [Microsoft.PowerShell.PSConsoleReadLine]::PreviousLine()
                } else {
                    Invoke-FzfUnifiedHistory
                }
            } catch {
                # Ignore PSReadLine failures from a stale handler.
            }
        }
        'DownArrow' = {
            try {
                $buffer = ''
                $cursor = 0
                [Microsoft.PowerShell.PSConsoleReadLine]::GetBufferState([ref]$buffer, [ref]$cursor)
                if ($buffer.Contains("`n")) {
                    [Microsoft.PowerShell.PSConsoleReadLine]::NextLine()
                } else {
                    [Microsoft.PowerShell.PSConsoleReadLine]::NextHistory()
                }
            } catch {
                # Ignore PSReadLine failures from a stale handler.
            }
        }
    }

    $tabEnabled = $env:OOODNAKOV_PSFZF_TAB -ne 'disabled'
    if ($tabEnabled -and $null -ne (Get-Command -Name 'Invoke-FzfUnifiedCompletion' -ErrorAction SilentlyContinue)) {
        $bindings['Tab'] = { Invoke-FzfUnifiedCompletion }
    }

    # Windows delivers Alt+letter using the active layout; with a Cyrillic
    # layout Alt+C arrives as Alt+с (U+0441). Keep the same directory picker
    # reachable from both layouts.
    $bindings['Alt+с'] = $bindings['Alt+c']

    foreach ($chord in $bindings.Keys) {
        foreach ($mode in @('', 'Insert', 'Command')) {
            $binding = @{ Chord = $chord; WarningAction = 'SilentlyContinue'; ErrorAction = 'Stop' }
            if ($mode) { $binding.ViMode = $mode }
            try {
                Set-PSReadLineKeyHandler @binding -ScriptBlock $bindings[$chord]
                $script:RegisteredBindings["$chord/$mode"] = $binding
            } catch {
                # Not every host supports every chord and Vi mode.
            }
        }
    }
}

function Unregister-FzfUnifiedKeyBindings {
    [CmdletBinding()]
    param()

    # A disabled import (or disabled Tab) must leave existing bindings alone.
    foreach ($binding in $script:RegisteredBindings.Values) {
        try {
            Remove-PSReadLineKeyHandler @binding
        } catch {
            # Handler may not be registered in this mode.
        }
    }
    $script:RegisteredBindings.Clear()
}

# ---------------------------------------------------------------------------
# Module bootstrap
# ---------------------------------------------------------------------------

$completionPath = Join-Path $script:ModuleRoot 'completion.ps1'
if (Test-Path -LiteralPath $completionPath) {
    . $completionPath
}

$interactiveHost = $false
try {
    $interactiveHost = [Environment]::UserInteractive -and -not [Console]::IsInputRedirected
} catch {
    $interactiveHost = $false
}

if (
    $interactiveHost -and
    $env:OOODNAKOV_FZF_UNIFIED -ne 'disabled' -and
    $null -ne (Get-Command -Name 'Set-PSReadLineKeyHandler' -ErrorAction SilentlyContinue)
) {
    try {
        Register-FzfUnifiedKeyBindings
    } catch {
        # An unusable PSReadLine state must not break module import.
    }
}

$ExecutionContext.SessionState.Module.OnRemove = {
    try {
        Unregister-FzfUnifiedKeyBindings
    } catch {
        # Removal is best effort.
    }
    $script:TransientPromptHandler = $null
}
