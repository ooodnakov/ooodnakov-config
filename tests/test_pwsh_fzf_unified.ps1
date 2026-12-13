<#
.SYNOPSIS
Smoke tests for the in-repo PwshFzfUnified PowerShell module and its preview renderer.

Run with: pwsh -NoProfile -File tests/test_pwsh_fzf_unified.ps1
#>

$RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path | Split-Path -Parent
$ErrorActionPreference = "Stop"

$ModuleDir = Join-Path $RepoRoot "home/.config/powershell/fzf-unified"
$ManifestPath = Join-Path $ModuleDir "PwshFzfUnified.psd1"
$PreviewScript = Join-Path $ModuleDir "fzf-unified-preview.ps1"

$ExportNames = @(
    "Set-FzfUnifiedOption"
    "Get-FzfUnifiedOption"
    "Register-FzfUnifiedKeyBindings"
    "Unregister-FzfUnifiedKeyBindings"
    "Invoke-FzfUnifiedHistory"
    "Invoke-FzfUnifiedFiles"
    "Invoke-FzfUnifiedDirectories"
    "Invoke-FzfUnifiedRipgrep"
    "Invoke-FzfUnifiedCompletion"
    "ConvertFrom-FzfUnifiedHistoryLines"
    "Format-FzfUnifiedHistoryRow"
)

$TempRoot = Join-Path ([System.IO.Path]::GetTempPath()) ("oooconf-fzf-unified-" + [guid]::NewGuid().ToString("N"))

Write-Host "=== PwshFzfUnified Test Suite ===" -ForegroundColor Cyan
Write-Host "Testing $ModuleDir" -ForegroundColor Cyan

$TestPassed = 0
$TestFailed = 0

function Assert-True($Condition, $Message) {
    if ($Condition) {
        Write-Host "  [PASS] $Message" -ForegroundColor Green
        $script:TestPassed++
    } else {
        Write-Host "  [FAIL] $Message" -ForegroundColor Red
        $script:TestFailed++
    }
}

function Remove-FzfUnifiedAnsi {
    param([string]$Text)
    return ($Text -replace "\x1b\[[0-9;]*m", '')
}

try {
    Write-Host "`n1. Parsing every module script..."
    $moduleFiles = @(Get-ChildItem -Path $ModuleDir -Recurse -File -Include *.ps1, *.psm1, *.psd1)
    Assert-True ($moduleFiles.Count -gt 0) "module directory contains parseable scripts"
    foreach ($file in $moduleFiles) {
        $parseTokens = $null
        $parseErrors = $null
        [System.Management.Automation.Language.Parser]::ParseFile(
            $file.FullName, [ref]$parseTokens, [ref]$parseErrors) | Out-Null
        $errorCount = if ($null -eq $parseErrors) { 0 } else { @($parseErrors).Count }
        if ($errorCount -gt 0) {
            foreach ($parseError in @($parseErrors)) {
                Write-Host "    $($parseError.Message) ($($file.Name):$($parseError.Extent.StartLineNumber))" -ForegroundColor Yellow
            }
        }
        Assert-True ($errorCount -eq 0) "$($file.Name) parses without errors"
    }

    Write-Host "`n2. Importing the module and checking the public surface..."
    $env:OOODNAKOV_FZF_UNIFIED = "disabled"
    Import-Module $ManifestPath -Force -WarningAction SilentlyContinue
    foreach ($name in $ExportNames) {
        $command = Get-Command -Name $name -Module "PwshFzfUnified" -ErrorAction SilentlyContinue
        Assert-True ($null -ne $command) "Get-Command resolves $name"
    }

    Write-Host "`n3. Checking option defaults..."
    $historyHeight = Get-FzfUnifiedOption -Name "HistoryHeight"
    Assert-True ($historyHeight -eq '~10') "HistoryHeight defaults to ~10 (got '$historyHeight')"

    Write-Host "`n4. Parsing history lines..."
    $rawLines = @('old', 'new1', 'new1', 'multi `', 'line2', '')
    $timestamps = @{ 'new1' = [datetime]'2024-01-02 03:04:05' }
    $entries = @(ConvertFrom-FzfUnifiedHistoryLines -Lines $rawLines -TimestampByCommand $timestamps)
    Assert-True ($entries.Count -eq 3) "parser returns 3 deduplicated entries (got $($entries.Count))"

    if ($entries.Count -eq 3) {
        # Only the trailing backtick is stripped; the space before it is user content.
        $continuedCommand = "multi " + "`n" + "line2"
        Assert-True ($entries[0].Rank -eq 1 -and $entries[0].Command -eq $continuedCommand) "newest entry is the joined continuation at rank 1"
        Assert-True ($entries[1].Rank -eq 2 -and $entries[1].Command -eq 'new1') "deduplicated command is rank 2"
        Assert-True ($entries[1].Timestamp -eq [datetime]'2024-01-02 03:04:05') "rank 2 carries its timestamp"
        Assert-True ($entries[2].Rank -eq 3 -and $entries[2].Command -eq 'old' -and $null -eq $entries[2].Timestamp) "oldest entry is rank 3 with no timestamp"
    } else {
        Assert-True $false "parser returned the expected entry count"
    }

    Write-Host "`n5. Formatting a history row..."
    $rankTwo = [pscustomobject]@{
        Rank      = 2
        Command   = 'new1'
        Timestamp = [datetime]'2024-01-02 03:04:05'
    }
    $row = Format-FzfUnifiedHistoryRow -Entry $rankTwo -RankWidth 3 -Colors @{
        Event = '33'; Date = '90'; Time = '36'; Command = ''
    }
    $plainRow = Remove-FzfUnifiedAnsi -Text $row
    $fields = @($plainRow.Trim() -split '\s+')
    Assert-True ($fields.Count -ge 4) "row has at least four fields (got '$plainRow')"
    if ($fields.Count -ge 4) {
        Assert-True ($fields[0] -eq '2') "field 1 is the rank"
        Assert-True ($fields[1] -eq '2024-01-02') "field 2 is the date"
        Assert-True ($fields[2] -eq '03:04:05') "field 3 is the time"
        Assert-True ($fields[3] -eq 'new1') "field 4 is the command"
    }

    Write-Host "`n6. Checking the history picker and completion rows..."
    $module = Get-Module PwshFzfUnified
    New-Item -ItemType Directory -Path $TempRoot -Force | Out-Null
    $historyFile = Join-Path $TempRoot 'history.txt'
    Set-Content -LiteralPath $historyFile -Value @('old', 'OLD', 'old', 'multi `', '  ', 'next {0}')
    $probe = & $module {
        param($File)
        $state = @{ Restores = 0 }
        function Get-PSReadLineOption { @{ HistorySavePath = $File } }
        function Get-History { @{ CommandLine = 'old'; StartExecutionTime = [datetime]'2024-01-02 03:04:05' } }
        function Invoke-FzfUnifiedPromptRestore { $state.Restores++ }
        function Set-Clipboard { param($Value) $state.Copied = $Value }
        function Invoke-FzfUnifiedProcess {
            param($Arguments, $InputLines, [switch]$NullDelimited)
            $state.Rows = $InputLines
            $state.Nul = $NullDelimited.IsPresent
            @{ ExitCode = 0; Lines = @('ctrl-y', '3 - - display only') }
        }
        Invoke-FzfUnifiedHistory
        $state
    } $historyFile
    Assert-True ($probe.Nul -and $probe.Rows.Count -eq 4) "history picker sends distinct commands with NUL separators"
    Assert-True ((Remove-FzfUnifiedAnsi $probe.Rows[1]) -ceq "2 - - multi `n  ") "blank continuation terminates a multiline command"
    Assert-True ((Remove-FzfUnifiedAnsi $probe.Rows[2]) -ceq '3 2024-01-02 03:04:05 old') "picker and public formatter agree on timestamps"
    Assert-True ((Remove-FzfUnifiedAnsi $probe.Rows[3]) -ceq '4 - - OLD') "timestamps are case-sensitive"
    Assert-True ($probe.Copied -ceq 'old' -and $probe.Restores -eq 1) "Ctrl-Y copies the original command by rank and restores the prompt"
    $positions = & $module {
        function Get-PSReadLineOption { @{ ExtraPromptLineCount = $extraLines } }
        $extraLines = 0
        $scrolled = Get-FzfUnifiedPromptRow -BeforePicker 22 -AfterPicker 13
        $repeated = Get-FzfUnifiedPromptRow -BeforePicker 13 -AfterPicker 13
        $extraLines = 1
        $wrapped = Get-FzfUnifiedPromptRow -BeforePicker 22 -AfterPicker 13 -InputRows 2
        $clipped = Get-FzfUnifiedPromptRow -BeforePicker 5 -AfterPicker 1 -InputRows 2
        @{ Scrolled = $scrolled; Repeated = $repeated; Wrapped = $wrapped; Clipped = $clipped }
    }
    Assert-True ($positions.Scrolled -eq 13 -and $null -eq $positions.Repeated) "history follows the scrolled prompt once without drifting on repeated Esc"
    Assert-True ($positions.Wrapped -eq 10 -and $positions.Clipped -eq 0) "prompt accounts for wrapped input and stays inside the console"

    $candidates = @(
        [pscustomobject]@{ ListItemText = 'first'; CompletionText = "'.\a b.txt'" }
        [pscustomobject]@{ ListItemText = 'second'; CompletionText = "'.\O''Brien.txt'" }
        [pscustomobject]@{ ListItemText = 'third'; CompletionText = '.\-18-windows.xml' }
        [pscustomobject]@{ ListItemText = "fourth`titem"; CompletionText = "'тест`t`nabc'" }
    )
    $rows = & $module { param($c) ConvertTo-FzfUnifiedCompletionRows $c } $candidates
    $decode = { param($hex) [System.Text.Encoding]::UTF8.GetString([Convert]::FromHexString($hex)) }
    $previewQuoted = $rows[0].Split("`t")[2]
    Assert-True ((& $decode $previewQuoted) -eq '.\a b.txt') "quoted completion text decodes to its raw path (got '$(& $decode $previewQuoted)')"
    $previewApostrophe = $rows[1].Split("`t")[2]
    Assert-True ((& $decode $previewApostrophe) -eq ".\O'Brien.txt") "apostrophes survive hex encoding (got '$(& $decode $previewApostrophe)')"
    $previewPlain = $rows[2].Split("`t")[2]
    Assert-True ((& $decode $previewPlain) -eq ".\-18-windows.xml") "plain completion text round-trips (got '$(& $decode $previewPlain)')"
    Assert-True ($previewPlain -match '^[0-9A-Fa-f]*$') "preview argument contains only hex digits (got '$previewPlain')"
    $pick = & $module {
        param($c)
        $state = @{ Opens = 0; Restores = 0 }
        function Invoke-FzfUnifiedPromptRestore { $state.Restores++ }
        function Invoke-FzfUnifiedProcess {
            param($Arguments, $InputLines, [switch]$NullDelimited)
            $state.Opens++
            $state.Preview = $Arguments[$Arguments.IndexOf('--preview') + 1]
            if ($state.Opens -eq 2) { return @{ ExitCode = 130; Lines = @() } }
            @{ ExitCode = 0; Lines = @($InputLines[3]) }
        }
        $state.Single = Select-FzfUnifiedCompletion @($c[0])
        $state.Selected = Select-FzfUnifiedCompletion $c
        $state.Cancelled = Select-FzfUnifiedCompletion $c
        $state
    } $candidates
    Assert-True ($pick.Single -ceq $candidates[0].CompletionText -and $pick.Opens -eq 2) "single candidate skips fzf"
    Assert-True ($pick.Selected -ceq $candidates[3].CompletionText) "selection preserves exact text without extra fields"
    Assert-True ($null -eq $pick.Cancelled -and $pick.Restores -eq 2) "cancel inserts nothing and repaints once"
    $sampleCommand = $pick.Preview.Replace('{3}', "'$previewQuoted'")
    $sampleErrors = $null
    [System.Management.Automation.Language.Parser]::ParseInput($sampleCommand, [ref]$null, [ref]$sampleErrors) | Out-Null
    Assert-True (@($sampleErrors).Count -eq 0) "hex preview command parses after fzf quoting"
    $gitRefs = & $module {
        function git { $global:LASTEXITCODE = 0; 'main'; 'maint'; 'topic' }
        Get-FzfUnifiedGitRefs -Candidates @() -Prefix 'mai'
        Get-FzfUnifiedGitRefs -Candidates @([pscustomobject]@{ CompletionText = 'main' }) -Prefix 'mai'
    }
    Assert-True (($gitRefs.CompletionText -join ',') -ceq 'main,maint,maint') "Git filters by prefix and deduplicates with zero or one native candidate"

    if (Get-Command fzf -CommandType Application -ErrorAction SilentlyContinue) {
        $actualPick = & $module {
            param($c)
            function Invoke-FzfUnifiedPromptRestore {}
            function Invoke-FzfUnifiedProcess {
                param($Arguments, $InputLines, [switch]$NullDelimited)
                Invoke-FzfUnifiedProcessCore -Arguments ($Arguments + '--filter=second') -InputLines $InputLines -NullDelimited:$NullDelimited
            }
            Select-FzfUnifiedCompletion $c
        } $candidates
        Assert-True ($actualPick -ceq $candidates[1].CompletionText) "real fzf returns the quoted completion without preview hex"
    }

    $untouched = & $module {
        function Remove-PSReadLineKeyHandler { 'removed' }
        Unregister-FzfUnifiedKeyBindings
    }
    Assert-True ($null -eq $untouched) "unloading a disabled module leaves existing key handlers alone"

    Write-Host "`n7. Preview smoke tests..."
    $sampleName = "sample-preview.txt"
    $samplePath = Join-Path $TempRoot $sampleName
    $marker = "FZFUNIFIEDMARKER"
    Set-Content -LiteralPath $samplePath -Value "first line", $marker -Encoding utf8

    $dirOutput = (& pwsh -NoProfile -NonInteractive -File $PreviewScript $TempRoot 2>&1 | Out-String)
    $dirExit = $LASTEXITCODE
    Assert-True ($dirExit -eq 0) "preview of a directory exits 0 (got $dirExit)"
    Assert-True ($dirOutput -match [regex]::Escape($sampleName)) "preview of a directory lists $sampleName"

    $fileOutput = (& pwsh -NoProfile -NonInteractive -File $PreviewScript $samplePath 2>&1 | Out-String)
    $fileExit = $LASTEXITCODE
    Assert-True ($fileExit -eq 0) "preview of a file exits 0 (got $fileExit)"
    Assert-True ($fileOutput -match [regex]::Escape($marker)) "preview of a file shows its content"

    $longPath = Join-Path $TempRoot "O'Brien-тест.txt"
    [IO.File]::WriteAllText($longPath, "first-only`n" + ("filler`n" * 600) + $marker)
    $selection = Join-Path $TempRoot 'selection.txt'
    Set-Content -LiteralPath $selection -Value "$($longPath):602:1:$marker" -Encoding utf8
    $lateHit = & pwsh -NoProfile -NonInteractive -File $PreviewScript -SelectionFile $selection 2>&1 | Out-String
    Assert-True ($lateHit.Contains($marker) -and -not $lateHit.Contains('first-only')) "preview centers a late hit in a path containing an apostrophe"

    $missingPath = Join-Path $TempRoot ("missing-" + [guid]::NewGuid().ToString("N"))
    $missingOutput = (& pwsh -NoProfile -NonInteractive -File $PreviewScript $missingPath 2>&1 | Out-String)
    $missingExit = $LASTEXITCODE
    Assert-True ($missingExit -eq 0) "preview of a missing path exits 0 (got $missingExit)"
    Assert-True ($missingOutput -match 'not found') "preview of a missing path reports it gracefully"
} catch {
    Assert-True $false "test suite ran without unhandled errors: $($_.Exception.Message)"
} finally {
    if (Test-Path -LiteralPath $TempRoot) {
        Remove-Item -LiteralPath $TempRoot -Recurse -Force
    }
}

Write-Host "`n=== Test Summary ===" -ForegroundColor Cyan
Write-Host "Passed: $TestPassed" -ForegroundColor Green
Write-Host "Failed: $TestFailed" -ForegroundColor $(if ($TestFailed -eq 0) { "Green" } else { "Red" })

if ($TestFailed -eq 0) {
    Write-Host "All PwshFzfUnified tests passed." -ForegroundColor Green
    exit 0
} else {
    Write-Host "Some PwshFzfUnified tests failed. Check output above." -ForegroundColor Red
    exit 1
}
