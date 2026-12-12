# FZF-based tab completion for PwshFzfUnified.
#
# Dot-sourced by PwshFzfUnified.psm1, so this file shares the module scope and
# may call the private helpers defined there (Invoke-FzfUnifiedProcess,
# Get-FzfUnifiedDefaultArguments, Get-FzfUnifiedPreviewPath, ...).

# CompletionText is the exact text to insert and may already be quoted
# ('.\a b.txt', '.\-dash.xml'). The preview takes the raw path encoded as hex:
# the fzf placeholder lands inside a PowerShell string, and hex digits cannot
# be broken by quotes, spaces, backticks, or $ in a filename.
function ConvertTo-FzfUnifiedCompletionPreviewArgument {
    [CmdletBinding()]
    param(
        [AllowNull()]
        [string]$CompletionText
    )

    if ([string]::IsNullOrEmpty($CompletionText)) {
        return ''
    }
    $target = $CompletionText
    if ($target.Length -ge 2 -and $target.StartsWith("'") -and $target.EndsWith("'")) {
        $target = $target.Substring(1, $target.Length - 2) -replace "''", "'"
    }
    return [Convert]::ToHexString([System.Text.Encoding]::UTF8.GetBytes($target))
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
        $completionMatches = @($completion.CompletionMatches)

        if ($completionMatches.Count -eq 0) {
            [Microsoft.PowerShell.PSConsoleReadLine]::MenuComplete()
            return
        }

        # A single candidate needs no picker: insert it exactly like the native
        # completion menu would.
        if ($completionMatches.Count -eq 1) {
            $only = [string]$completionMatches[0].CompletionText
            [Microsoft.PowerShell.PSConsoleReadLine]::Replace($completion.ReplacementIndex, $completion.ReplacementLength, $only)
            return
        }

        $rows = [System.Collections.Generic.List[string]]::new()
        $known = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::Ordinal)
        $tab = [string][char]9

        foreach ($match in $completionMatches) {
            $completionText = [string]$match.CompletionText
            [void]$known.Add($completionText)

            $display = ([string]$match.ListItemText) -replace "[\t\r\n]+", ' '
            if ([string]::IsNullOrEmpty($display)) {
                $display = $completionText
            }

            # CompletionText is the exact text to insert and may already be
            # quoted; the preview needs the raw path with its own escaping.
            $previewArg = ConvertTo-FzfUnifiedCompletionPreviewArgument -CompletionText $completionText

            $rows.Add($display + $tab + $completionText + $tab + $previewArg)
        }

        if ($env:OOODNAKOV_PSFZF_GIT -ne 'disabled' -and $line -match '^\s*git\s+(checkout|switch|diff|show|log|branch|merge|rebase)\b') {
            try {
                $gitRefs = [System.Collections.Generic.List[string]]::new()

                $branchAndTagRefs = & git for-each-ref '--format=%(refname:short)' refs/heads refs/tags 2>$null
                foreach ($ref in $branchAndTagRefs) {
                    if (-not [string]::IsNullOrWhiteSpace($ref)) {
                        $gitRefs.Add($ref.Trim())
                    }
                }

                $stashRefs = & git stash list '--format=%gd' 2>$null
                foreach ($ref in $stashRefs) {
                    if (-not [string]::IsNullOrWhiteSpace($ref)) {
                        $gitRefs.Add($ref.Trim())
                    }
                }

                foreach ($ref in $gitRefs) {
                    if ($known.Add($ref)) {
                        $previewRef = ConvertTo-FzfUnifiedCompletionPreviewArgument -CompletionText $ref
                        $rows.Add($ref + $tab + $ref + $tab + $previewRef)
                    }
                }
            } catch {
                # Git is optional: a missing repository, git binary or stash
                # must not remove the regular completion candidates.
            }
        }

        $previewPath = ConvertTo-FzfUnifiedQuotedPath -Path (Get-FzfUnifiedPreviewPath)

        $arguments = @(Get-FzfUnifiedDefaultArguments)
        $arguments += @(
            '--read0'
            '--delimiter', $tab
            '--with-nth', '1'
            '--height=~40%'
            '--header', 'ENTER: complete'
            '--preview', ('& ' + $previewPath + " ([Text.Encoding]::UTF8.GetString([Convert]::FromHexString({3})))")
            '--preview-window', 'right,50%,border-left'
            '--bind', 'ctrl-/:toggle-preview'
        )

        Invoke-FzfUnifiedPromptPrepare
        try {
            $result = Invoke-FzfUnifiedProcess -Arguments $arguments -InputLines $rows.ToArray() -NullDelimited
        } finally {
            Invoke-FzfUnifiedPromptRestore
        }

        if ($result.ExitCode -ne 0 -or @($result.Lines).Count -eq 0) {
            [Microsoft.PowerShell.PSConsoleReadLine]::InvokePrompt()
            return
        }

        $selected = [string]$result.Lines[0]
        $separator = $selected.IndexOf($tab, [System.StringComparison]::Ordinal)
        $completionText = if ($separator -ge 0) { $selected.Substring($separator + 1) } else { $selected }

        if ([string]::IsNullOrEmpty($completionText)) {
            [Microsoft.PowerShell.PSConsoleReadLine]::InvokePrompt()
            return
        }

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
