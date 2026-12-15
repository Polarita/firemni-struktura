<#
.SYNOPSIS
    Čistě syntaktická AST kontrola PowerShell skriptů (.ps1) bez jejich spuštění.
.DESCRIPTION
    Používá výhradně [System.Management.Automation.Language.Parser]::ParseFile,
    stejně jako bash -n nebo JavacTask.parse(). Nikdy nevyhodnocuje ani nespouští
    kontrolovaný soubor.
#>
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

if ($args.Count -lt 1) {
    [Console]::Error.WriteLine('Chybí vstupní soubory PowerShellu.')
    exit 2
}

$failed = $false
foreach ($path in $args) {
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) {
        [Console]::Error.WriteLine("${path}: soubor neexistuje nebo není běžný soubor.")
        $failed = $true
        continue
    }
    try {
        $resolved = (Resolve-Path -LiteralPath $path).Path
        $tokens = $null
        $errors = $null
        $null = [System.Management.Automation.Language.Parser]::ParseFile($resolved, [ref]$tokens, [ref]$errors)
        if ($null -ne $errors -and $errors.Count -gt 0) {
            $failed = $true
            foreach ($err in $errors) {
                [Console]::Error.WriteLine("${path}:$($err.Extent.StartLineNumber): $($err.Message)")
            }
        }
    } catch {
        $failed = $true
        [Console]::Error.WriteLine("${path}: $($_.Exception.Message)")
    }
}

if ($failed) {
    exit 1
}
