#requires -Version 7.0
<#
fzf preview renderer for PwshFzfUnified.

Standalone on purpose: no module imports, no helper-module dependencies, fast startup.
Called by fzf as:  <pwsh> -NoProfile -NonInteractive -File <this file> '<path>[:<line>]'
#>
[CmdletBinding()]
param(
    [Parameter(Position = 0)]
    [string]$Path,

    [Parameter(Position = 1)]
    [int]$Line = 0,

    [string]$SelectionFile
)

$ErrorActionPreference = 'SilentlyContinue'
$ProgressPreference = 'SilentlyContinue'
if (Get-Variable -Name PSStyle -ErrorAction SilentlyContinue) {
    $PSStyle.OutputRendering = 'Ansi'
}
try {
    [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
} catch {
    # Console may be unavailable when output is fully redirected.
}

function Get-FzfUnifiedCommandPath {
    param([string]$Name)
    $cmd = $ExecutionContext.InvokeCommand.GetCommand($Name, [System.Management.Automation.CommandTypes]::Application)
    if ($cmd) { return $cmd.Source }
    return $null
}

function Resolve-FzfUnifiedTildePath {
    param([string]$Value)
    if ($Value -eq '~') { return $HOME }
    if ($Value -like '~/*' -or $Value -like '~\*') {
        return (Join-Path -Path $HOME -ChildPath $Value.Substring(2))
    }
    return $Value
}

function Test-FzfUnifiedImageMagic {
    param([byte[]]$Bytes, [int]$Count)
    if ($Count -lt 12) { return $false }
    if ($Bytes[0] -eq 0x89 -and $Bytes[1] -eq 0x50 -and $Bytes[2] -eq 0x4E -and $Bytes[3] -eq 0x47) { return $true } # PNG
    if ($Bytes[0] -eq 0xFF -and $Bytes[1] -eq 0xD8 -and $Bytes[2] -eq 0xFF) { return $true }                     # JPEG
    if ($Bytes[0] -eq 0x47 -and $Bytes[1] -eq 0x49 -and $Bytes[2] -eq 0x46 -and $Bytes[3] -eq 0x38) { return $true } # GIF
    if ($Bytes[0] -eq 0x42 -and $Bytes[1] -eq 0x4D) { return $true }                                            # BMP
    if ($Bytes[0] -eq 0x49 -and $Bytes[1] -eq 0x49 -and $Bytes[2] -eq 0x2A -and $Bytes[3] -eq 0x00) { return $true } # TIFF LE
    if ($Bytes[0] -eq 0x4D -and $Bytes[1] -eq 0x4D -and $Bytes[2] -eq 0x00 -and $Bytes[3] -eq 0x2A) { return $true } # TIFF BE
    if ($Bytes[0] -eq 0x52 -and $Bytes[1] -eq 0x49 -and $Bytes[2] -eq 0x46 -and $Bytes[3] -eq 0x46 -and
        $Bytes[8] -eq 0x57 -and $Bytes[9] -eq 0x45 -and $Bytes[10] -eq 0x42 -and $Bytes[11] -eq 0x50) { return $true } # WEBP
    return $false
}

$imageExtensions = @('.png', '.jpg', '.jpeg', '.gif', '.webp', '.bmp', '.svg', '.ico', '.tif', '.tiff', '.avif')
$archiveExtensions = @('.zip', '.tar', '.gz', '.tgz', '.bz2', '.xz', '.7z', '.rar')

try {
    if ($SelectionFile) {
        $Path = [IO.File]::ReadAllText($SelectionFile).TrimEnd("`r", "`n")
    }
    if ([string]::IsNullOrWhiteSpace($Path)) {
        exit 0
    }

    $target = Resolve-FzfUnifiedTildePath -Value $Path
    $requestedLine = $Line

    # fzf may hand us "<file>:<line>[:<column>]" (ripgrep style). Use it when the
    # literal path does not exist but the file part does.
    $item = Get-Item -LiteralPath $target -Force
    if (-not $item) {
        if ($target -match '^(?<file>.+?):(?<line>[0-9]+)(?::[0-9]+)?(?::.*)?$') {
            $target = $Matches['file']
            $item = Get-Item -LiteralPath $target -Force
            if ($requestedLine -le 0) {
                $requestedLine = [int]$Matches['line']
            }
        }
    }

    if (-not $item) {
        Write-Host "not found: $target"
        exit 0
    }

    # Symlinked files/directories: show the link, then preview the resolved target.
    if ($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) {
        $linkTarget = if ($item.PSObject.Properties['LinkTarget']) { $item.LinkTarget } else { $item.Target }
        if (-not $linkTarget) { $linkTarget = $item.Target }
        if ($linkTarget) {
            Write-Host "symlink -> $linkTarget"
            Write-Host ''
            $resolved = $linkTarget
            if (-not [System.IO.Path]::IsPathRooted($resolved)) {
                $resolved = Join-Path -Path (Split-Path -Parent $item.FullName) -ChildPath $resolved
            }
            $resolved = [System.IO.Path]::GetFullPath($resolved)
            if (Test-Path -LiteralPath $resolved) {
                $target = $resolved
                $item = Get-Item -LiteralPath $target -Force
            }
        }
    }

    $fullPath = $item.FullName

    if ($item.PSIsContainer) {
        $git = Get-FzfUnifiedCommandPath -Name 'git'
        if ($git) {
            & $git --no-optional-locks -C $fullPath status --short --branch 2>$null | Select-Object -First 40
            if ($LASTEXITCODE -eq 0) { Write-Host '' }
        }

        $eza = Get-FzfUnifiedCommandPath -Name 'eza'
        if ($eza) {
            & $eza -1 --color=always --icons=always -- $fullPath
            exit 0
        }

        $tree = if (-not $IsWindows) { Get-FzfUnifiedCommandPath -Name 'tree' }
        if ($tree) {
            & $tree -C -L 1 -- $fullPath
            exit 0
        }

        Get-ChildItem -LiteralPath $fullPath |
            Select-Object Mode, Length, Name |
            Format-Table -AutoSize
        exit 0
    }

    # Sniff the first 8 KiB once: image magic + binary detection.
    $head = [byte[]]::new(8192)
    $headCount = 0
    try {
        $stream = [System.IO.File]::OpenRead($fullPath)
        try {
            $headCount = $stream.Read($head, 0, $head.Length)
        } finally {
            $stream.Dispose()
        }
    } catch {
        $headCount = 0
    }

    $extension = $item.Extension.ToLowerInvariant()

    $isImage = $imageExtensions -contains $extension
    if (-not $isImage) {
        $isImage = Test-FzfUnifiedImageMagic -Bytes $head -Count $headCount
    }

    if ($isImage) {
        $chafa = Get-FzfUnifiedCommandPath -Name 'chafa'
        if ($chafa) {
            $columns = if ($env:FZF_PREVIEW_COLUMNS) { $env:FZF_PREVIEW_COLUMNS } else { '80' }
            $rows = if ($env:FZF_PREVIEW_LINES) { $env:FZF_PREVIEW_LINES } else { '24' }
            & $chafa -s "$($columns)x$($rows)" -- $fullPath
            exit 0
        }

        $inWezTerm = ($env:TERM_PROGRAM -eq 'WezTerm') -or [bool]$env:WEZTERM_EXECUTABLE
        $wezterm = Get-FzfUnifiedCommandPath -Name 'wezterm'
        if ($inWezTerm -and $wezterm) {
            & $wezterm imgcat -- $fullPath
            exit 0
        }

        Write-Host "$(Split-Path -Leaf $fullPath) (image preview needs chafa or WezTerm imgcat)"
        exit 0
    }

    if ($archiveExtensions -contains $extension) {
        $sevenZip = Get-FzfUnifiedCommandPath -Name '7z'
        if ($sevenZip) {
            & $sevenZip l -- $fullPath
        } else {
            Write-Host "$(Split-Path -Leaf $fullPath) (archive content listing needs 7z)"
        }
        exit 0
    }

    if ([array]::IndexOf($head, [byte]0, 0, $headCount) -ge 0) {
        $kind = if ($extension) { $extension.TrimStart('.').ToUpperInvariant() } else { 'binary' }
        Write-Host "binary: $($item.Name) ($($item.Length) bytes, $kind)"
        Format-Hex -LiteralPath $fullPath -Count 256
        exit 0
    }

    # Center ripgrep hits locally so even a hit far past line 500 is visible.
    $first = 1
    $last = 500
    if ($requestedLine -gt 0) {
        $height = if ($env:FZF_PREVIEW_LINES) { [int]$env:FZF_PREVIEW_LINES } else { 24 }
        $first = [math]::Max(1, $requestedLine - ($height -shr 1))
        $last = $requestedLine + 250
    }
    $bat = Get-FzfUnifiedCommandPath -Name 'bat'
    if ($bat) {
        $batArgs = @('--style=numbers', '--color=always', '--pager=never', '--line-range', "$($first):$last")
        if ($requestedLine -gt 0) {
            $batArgs += @('--highlight-line', "$requestedLine")
        }
        $batArgs += @('--', $fullPath)
        & $bat @batArgs
    } else {
        if ($requestedLine -gt 0) {
            Write-Host "# line $requestedLine"
        }
        $lines = [Linq.Enumerable]::Skip([IO.File]::ReadLines($fullPath), ($first - 1))
        [Linq.Enumerable]::Take($lines, ($last - $first + 1))
    }
    exit 0
} catch {
    # A preview must never surface a stack trace into the fzf window.
    Write-Host "preview error: $($_.Exception.Message)"
}

exit 0
