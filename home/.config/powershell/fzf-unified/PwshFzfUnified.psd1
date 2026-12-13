@{
    RootModule           = 'PwshFzfUnified.psm1'
    ModuleVersion        = '1.1.2'
    GUID                 = '2f0d6c34-8a51-4c7e-9d0b-6c3e5a7b9f21'
    Author               = 'ooodnakov'
    Description          = 'Single owned fzf integration for PowerShell: history, files, directories, ripgrep, and Tab completion.'
    PowerShellVersion    = '7.0'
    CompatiblePSEditions = @('Core')
    FunctionsToExport    = @(
        'Set-FzfUnifiedOption'
        'Get-FzfUnifiedOption'
        'Register-FzfUnifiedKeyBindings'
        'Unregister-FzfUnifiedKeyBindings'
        'Invoke-FzfUnifiedHistory'
        'Invoke-FzfUnifiedFiles'
        'Invoke-FzfUnifiedDirectories'
        'Invoke-FzfUnifiedRipgrep'
        'Invoke-FzfUnifiedCompletion'
        'ConvertFrom-FzfUnifiedHistoryLines'
        'Format-FzfUnifiedHistoryRow'
    )
    CmdletsToExport      = @()
    VariablesToExport    = @()
    AliasesToExport      = @()
}
