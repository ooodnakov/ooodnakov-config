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

# ---------------------------------------------------------------------------
# fzf discovery and process plumbing
# ---------------------------------------------------------------------------

function Get-FzfUnifiedFzfPath {
    [CmdletBinding()]
    param()

    $command = Get-Command -Name 'fzf' -ErrorAction SilentlyContinue | Select-Object -First 1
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

function ConvertTo-FzfUnifiedQuotedPath {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)]
        [string]$Path
    )

    if ($Path -match '[\s"'']') {
        return "'" + ($Path -replace "'", "''") + "'"
    }
    return $Path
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
            if ($null -ne $InputLines) {
                foreach ($line in $InputLines) {
                    if ($NullDelimited) {
                        $writer.Write([string]$line)
                        $writer.Write([char]0)
                    } else {
                        $writer.Write([string]$line)
                        $writer.Write("`n")
                    }
                }
            }
            $writer.Flush()
            $writer.Close()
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
            & $script:TransientPromptHandler
        } catch {
            # Transient prompt collapse is cosmetic; the picker still runs.
        }
    }
}

function Invoke-FzfUnifiedPromptRestore {
    $previousEncoding = [Console]::OutputEncoding
    try {
        [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
        [Microsoft.PowerShell.PSConsoleReadLine]::InvokePrompt()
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

function ConvertFrom-FzfUnifiedHistoryLines {
    [CmdletBinding()]
    param(
        [AllowNull()]
        [AllowEmptyCollection()]
        [string[]]$Lines,

        [AllowNull()]
        [hashtable]$TimestampByCommand
    )

    $commands = [System.Collections.Generic.List[string]]::new()
    $buffer = $null

    if ($null -ne $Lines) {
        foreach ($line in $Lines) {
            if ($null -eq $line) {
                continue
            }
            if ($line -match '^\s*$') {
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
    $entries = [System.Collections.Generic.List[object]]::new()
    for ($index = $commands.Count - 1; $index -ge 0; $index--) {
        $command = $commands[$index]
        if (-not $seen.Add($command)) {
            continue
        }
        $timestamp = $null
        if ($null -ne $TimestampByCommand -and $TimestampByCommand.ContainsKey($command)) {
            $timestamp = $TimestampByCommand[$command]
        }
        $entries.Add([pscustomobject]@{
                Rank      = $entries.Count + 1
                Command   = $command
                Timestamp = $timestamp
            })
    }

    foreach ($entry in $entries) {
        $entry
    }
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

    if ($null -eq $Colors) {
        $Colors = @{}
    }
    if ($RankWidth -lt 1) {
        $RankWidth = 1
    }

    $rankText = ([string]$Entry.Rank).PadLeft($RankWidth)
    $dateText = '-'
    $timeText = '-'
    if ($null -ne $Entry.Timestamp) {
        $timestamp = $Entry.Timestamp
        if ($timestamp -isnot [datetime]) {
            try {
                $timestamp = [datetime]$timestamp
            } catch {
                $timestamp = $null
            }
        }
        if ($null -ne $timestamp) {
            $dateText = $timestamp.ToString('yyyy-MM-dd')
            $timeText = $timestamp.ToString('HH:mm:ss')
        }
    }

    $rankField = Format-FzfUnifiedAnsiText -Text $rankText -Sgr ([string]$Colors['Event'])
    $dateField = Format-FzfUnifiedAnsiText -Text $dateText -Sgr ([string]$Colors['Date'])
    $timeField = Format-FzfUnifiedAnsiText -Text $timeText -Sgr ([string]$Colors['Time'])
    $commandField = Format-FzfUnifiedAnsiText -Text ([string]$Entry.Command) -Sgr ([string]$Colors['Command'])

    return "$rankField $dateField $timeField $commandField"
}

function Invoke-FzfUnifiedHistory {
    [CmdletBinding()]
    param()

    Invoke-FzfUnifiedPromptPrepare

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

    $timestamps = @{}
    foreach ($item in @(Get-History -ErrorAction SilentlyContinue)) {
        if ([string]::IsNullOrEmpty($item.CommandLine)) {
            continue
        }
        $timestamps[$item.CommandLine] = $item.StartExecutionTime
    }

    $entries = @(ConvertFrom-FzfUnifiedHistoryLines -Lines $historyLines.ToArray() -TimestampByCommand $timestamps)

    $rankWidth = 1
    foreach ($entry in $entries) {
        $width = ([string]$entry.Rank).Length
        if ($width -gt $rankWidth) {
            $rankWidth = $width
        }
    }

    $colors = Get-FzfUnifiedThemeColors
    $rows = foreach ($entry in $entries) {
        Format-FzfUnifiedHistoryRow -Entry $entry -RankWidth $rankWidth -Colors $colors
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

    $result = Invoke-FzfUnifiedProcess -Arguments $arguments -InputLines @($rows) -NullDelimited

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
                $entry = $entries | Where-Object { $_.Rank -eq $rank } | Select-Object -First 1
                if ($null -ne $entry) {
                    $command = [string]$entry.Command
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

    Invoke-FzfUnifiedPromptRestore
}

# ---------------------------------------------------------------------------
# Files and directories
# ---------------------------------------------------------------------------

function Invoke-FzfUnifiedFiles {
    [CmdletBinding()]
    param()

    $previewPath = (Get-FzfUnifiedPreviewPath) -replace "'", "''"
    $preview = "& '$previewPath' {}"

    $arguments = @(Get-FzfUnifiedDefaultArguments)
    $arguments += '--walker=file,dir,follow,hidden'
    $arguments += '--walker-skip=.git,node_modules,target,dist,build'
    $arguments += "--height=$($script:Settings['PickerHeight'])"
    $arguments += '--preview', $preview
    $arguments += "--preview-window=$($script:Settings['PreviewWindow'])"
    $arguments += '--bind', 'ctrl-/:change-preview-window(right,60%,border-left|down,60%,border-top|hidden|)'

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

        $insertText = ConvertTo-FzfUnifiedQuotedPath -Path $selection
        try {
            $buffer = ''
            $cursor = 0
            [Microsoft.PowerShell.PSConsoleReadLine]::GetBufferState([ref]$buffer, [ref]$cursor)
            if ($cursor -lt $buffer.Length -and -not [char]::IsWhiteSpace($buffer[$cursor])) {
                $insertText += ' '
            }
            [Microsoft.PowerShell.PSConsoleReadLine]::Insert($insertText)
        } catch {
            # PSReadLine is unavailable outside an interactive host.
        }
    } finally {
        Invoke-FzfUnifiedPromptRestore
    }
}

function Invoke-FzfUnifiedDirectories {
    [CmdletBinding()]
    param()

    $previewPath = (Get-FzfUnifiedPreviewPath) -replace "'", "''"
    $preview = "& '$previewPath' {}"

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
    $reload = "rg --column --line-number --no-heading --color=always --smart-case --hidden --glob '!.git/*' {q}"
    $previewPath = (Get-FzfUnifiedPreviewPath) -replace "'", "''"
    $preview = "& '$previewPath' '{1}:{2}'"

    $arguments = @(Get-FzfUnifiedDefaultArguments)
    $arguments += '--disabled'
    $arguments += '--query', $query
    $arguments += '--scheme=default'
    $arguments += '--prompt', 'rg> '
    $arguments += '--header', 'ENTER: insert editor command'
    $arguments += '--bind', "start:reload:$reload"
    $arguments += '--bind', "change:reload:$reload"
    $arguments += '--delimiter', ':'
    $arguments += '--preview', $preview
    $arguments += '--preview-window', 'up,60%,border-bottom,+{2}+3/3,~3'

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

        $file = $null
        $lineNumber = $null
        if ($selection -match '^(?<file>.+?):(?<line>\d+)(?::\d+)?(?::|$)') {
            $file = [string]$Matches['file']
            $lineNumber = [string]$Matches['line']
        } else {
            $parts = $selection -split ':'
            if ($parts.Count -lt 2) {
                return
            }
            $file = [string]$parts[0]
            $lineNumber = [string]$parts[1]
        }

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
                } elseif ([string]::IsNullOrWhiteSpace($buffer)) {
                    [Microsoft.PowerShell.PSConsoleReadLine]::NextHistory()
                } else {
                    # NextHistory ignores the typed text and is a no-op at the
                    # newest entry. With input, open the picker prefiltered by
                    # that input instead of silently doing nothing.
                    Invoke-FzfUnifiedHistory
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
        $handler = $bindings[$chord]
        try {
            Set-PSReadLineKeyHandler -Chord $chord -ScriptBlock $handler -WarningAction SilentlyContinue
        } catch {
            # Some hosts reject a chord; keep binding the rest.
        }
        try {
            Set-PSReadLineKeyHandler -Chord $chord -ViMode Insert -ScriptBlock $handler -WarningAction SilentlyContinue
        } catch {
            # Vi insert mode may not be available.
        }
        try {
            Set-PSReadLineKeyHandler -Chord $chord -ViMode Command -ScriptBlock $handler -WarningAction SilentlyContinue
        } catch {
            # Vi command mode may not be available.
        }
    }

}

function Unregister-FzfUnifiedKeyBindings {
    [CmdletBinding()]
    param()

    $chords = @('Ctrl+r', 'Ctrl+t', 'Alt+c', 'Alt+с', 'Ctrl+g', 'Tab', 'UpArrow', 'DownArrow')
    foreach ($chord in $chords) {
        try {
            Remove-PSReadLineKeyHandler -Chord $chord -WarningAction SilentlyContinue
        } catch {
            # Handler may not be registered in this mode.
        }
        try {
            Remove-PSReadLineKeyHandler -Chord $chord -ViMode Insert -WarningAction SilentlyContinue
        } catch {
            # Vi insert mode may not be available.
        }
        try {
            Remove-PSReadLineKeyHandler -Chord $chord -ViMode Command -WarningAction SilentlyContinue
        } catch {
            # Vi command mode may not be available.
        }
    }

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
    $env:OOODNAKOV_FZF_UNIFIED -ne 'disabled' -and
    -not [string]::IsNullOrEmpty((Get-FzfUnifiedFzfPath)) -and
    $null -ne (Get-Command -Name 'Set-PSReadLineKeyHandler' -ErrorAction SilentlyContinue) -and
    $interactiveHost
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
