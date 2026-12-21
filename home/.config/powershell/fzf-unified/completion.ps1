# FZF-based tab completion for PwshFzfUnified.
#
# Dot-sourced by PwshFzfUnified.psm1, so this file shares the module scope and
# may call the private helpers defined there (Invoke-FzfUnifiedProcess,
# Get-FzfUnifiedDefaultArguments, Get-FzfUnifiedPreviewCommand, ...).

function Get-FzfUnifiedGitRefs {
    param($Candidates, [string]$Prefix)

    if ($Prefix.StartsWith('-')) { return }
    $known = [System.Collections.Generic.HashSet[string]]::new([StringComparer]::Ordinal)
    foreach ($candidate in $Candidates) {
        [void]$known.Add($candidate.CompletionText)
    }

    try {
        $refs = @(& git for-each-ref '--format=%(refname:short)' refs/heads refs/tags 2>$null)
        if ($LASTEXITCODE -ne 0) { return }
        if ('stash@{'.StartsWith($Prefix, [StringComparison]::OrdinalIgnoreCase) -or $Prefix.StartsWith('stash@{')) {
            $refs += @(& git stash list '--format=%gd' 2>$null)
        }
        foreach ($ref in $refs) {
            if ($ref -and $ref.StartsWith($Prefix, [StringComparison]::OrdinalIgnoreCase) -and $known.Add($ref)) {
                $text = ConvertTo-FzfUnifiedQuotedPath -Path $ref
                [System.Management.Automation.CompletionResult]::new($text, $ref, 'ParameterValue', $ref)
            }
        }
    } catch {
        # Git is optional. Keep the native candidates if it is unavailable.
    }
}

function ConvertTo-FzfUnifiedCompletionRows {
    param($Candidates)

    # Keep the original text out of the transport. Tabs, newlines and quoting
    # in CompletionText must survive selection exactly as supplied by PowerShell.
    $rows = [string[]]::new($Candidates.Count)
    for ($i = 0; $i -lt $Candidates.Count; $i++) {
        $candidate = $Candidates[$i]
        $target = [string]$candidate.CompletionText
        $display = [string]$candidate.ListItemText
        if (-not $display) { $display = $target }
        $display = $display -replace '[\t\r\n]+', ' '

        if ($target.Length -ge 2 -and $target.StartsWith("'") -and $target.EndsWith("'")) {
            $target = $target.Substring(1, $target.Length - 2).Replace("''", "'")
        }
        $target = ConvertTo-FzfUnifiedForwardSlashPath -Path $target
        $hex = [Convert]::ToHexString([Text.Encoding]::UTF8.GetBytes($target))
        $rows[$i] = "$display`t$i`t$hex"
    }
    return ,$rows
}

function Select-FzfUnifiedCompletion {
    param($Candidates)

    if ($Candidates.Count -eq 1) { return ConvertTo-FzfUnifiedCompletionText -Text $Candidates[0].CompletionText }
    $rows = ConvertTo-FzfUnifiedCompletionRows -Candidates $Candidates
    $arguments = @(Get-FzfUnifiedDefaultArguments)
    $arguments += @(
        '--read0'
        '--delimiter', "`t"
        '--with-nth', '1'
        "--height=$($script:Settings['PickerHeight'])"
        '--header', 'ENTER: complete'
        '--preview', ("$(Get-FzfUnifiedPreviewCommand) ([Text.Encoding]::UTF8.GetString([Convert]::FromHexString({3})))")
        '--preview-window', 'right,50%,border-left'
        '--bind', 'ctrl-/:toggle-preview'
    )

    Invoke-FzfUnifiedPromptPrepare
    try {
        $result = Invoke-FzfUnifiedProcess -Arguments $arguments -InputLines $rows -NullDelimited
    } finally {
        Invoke-FzfUnifiedPromptRestore
    }
    if ($result.ExitCode -eq 0 -and $result.Lines.Count -and $result.Lines[0] -match '^[^\t]*\t(\d+)\t') {
        $index = [int]$Matches[1]
        if ($index -lt $Candidates.Count) { return ConvertTo-FzfUnifiedCompletionText -Text $Candidates[$index].CompletionText }
    }
}


function Invoke-FzfUnifiedCompletion {
    [CmdletBinding()]
    param()

    $line = $null
    $cursor = 0

    try {
        [Microsoft.PowerShell.PSConsoleReadLine]::GetBufferState([ref]$line, [ref]$cursor)

        if ([string]::IsNullOrWhiteSpace($line)) {
            [Microsoft.PowerShell.PSConsoleReadLine]::MenuComplete()
            return
        }

        $completion = [System.Management.Automation.CommandCompletion]::CompleteInput($line, $cursor, $null)
        $candidates = $completion.CompletionMatches
        if ($env:OOODNAKOV_PSFZF_GIT -ne 'disabled' -and
            $completion.ReplacementIndex -ge 0 -and $completion.ReplacementIndex -le $cursor -and
            $line.Substring(0, $completion.ReplacementIndex) -match '^\s*git\s+(checkout|switch|diff|show|log|branch|merge|rebase)\s+') {
            $prefix = $line.Substring($completion.ReplacementIndex, $cursor - $completion.ReplacementIndex)
            # CompleteInput can return a read-only collection, even for zero matches.
            $candidates = @($candidates) + @(Get-FzfUnifiedGitRefs -Candidates $candidates -Prefix $prefix)
        }

        if ($candidates.Count -eq 0) {
            [Microsoft.PowerShell.PSConsoleReadLine]::MenuComplete()
            return
        }
        $completionText = Select-FzfUnifiedCompletion -Candidates $candidates
        if (-not $completionText) { return }

        [Microsoft.PowerShell.PSConsoleReadLine]::Replace($completion.ReplacementIndex, $completion.ReplacementLength, $completionText)
    } catch {
        try {
            [Microsoft.PowerShell.PSConsoleReadLine]::MenuComplete()
        } catch {
            # MenuComplete is the last-resort fallback; nothing else to try.
        }

        try {
            [Microsoft.PowerShell.PSConsoleReadLine]::InvokePrompt()
        } catch {
            # Redrawing the prompt is best effort on a broken console.
        }
    }
}
