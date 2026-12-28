# Installs Codex Exporter 0.6+ and safely replaces its marked PowerShell profile block.
[CmdletBinding()]
param(
    [string]$InstallDir = 'C:\projects\CodexTools',
    [string]$PythonPath = '',
    [string]$ExportDir = '',
    [string]$ProfilePath = '',
    [switch]$AppendProfile,
    [switch]$InstallSkill,
    [switch]$InstallPackage,
    [switch]$InstallTiktoken,
    [switch]$RepairCommandPath,
    [switch]$Force
)

$ErrorActionPreference = 'Stop'
$repoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$sourceScript = Join-Path $repoRoot 'Export-CodexThread.py'
$sourcePackage = Join-Path $repoRoot 'codex_exporter'
$catalogModules = @('session_catalog.py', 'session_commands.py')
$sourceHelper = Join-Path $repoRoot 'powershell\CodexThreadExport-profile-block.v8.ps1'
$sourcePathRepair = Join-Path $repoRoot 'powershell\Repair-CodexExporterPath.ps1'
$sourceOverrides = Join-Path $repoRoot 'powershell\CodexExporter-ArchiveOverrides.ps1'

foreach ($required in @($sourceScript, $sourcePackage, $sourceHelper, $sourcePathRepair, $sourceOverrides)) {
    if (-not (Test-Path -LiteralPath $required)) { throw "Required source missing: $required" }
}

foreach ($moduleName in $catalogModules) {
    if (-not (Test-Path -LiteralPath (Join-Path $sourcePackage $moduleName) -PathType Leaf)) {
        throw "Required session catalog module missing: $moduleName"
    }
}
if (-not $PythonPath) { $PythonPath = (Get-Command python -ErrorAction Stop).Source }
$PythonPath = [System.IO.Path]::GetFullPath($PythonPath)
if (-not (Test-Path -LiteralPath $PythonPath -PathType Leaf)) { throw "Python executable not found: $PythonPath" }

$installPath = [System.IO.Path]::GetFullPath($InstallDir)
if ($installPath.TrimEnd('\','/') -eq $repoRoot.TrimEnd('\','/')) { throw 'InstallDir must differ from the source checkout.' }
$installedScript = Join-Path $installPath 'Export-CodexThread.py'
$installedPackage = Join-Path $installPath 'codex_exporter'
$installedHelper = Join-Path $installPath 'CodexThreadExport-profile-block.v8.ps1'
$installedPathRepair = Join-Path $installPath 'Repair-CodexExporterPath.ps1'
$installedOverrides = Join-Path $installPath 'CodexExporter-ArchiveOverrides.ps1'
New-Item -ItemType Directory -Force -Path $installPath | Out-Null
if (Test-Path -LiteralPath $installedScript) {
    $backupRoot = Join-Path $installPath ('backups\upgrade-' + (Get-Date -Format 'yyyyMMdd-HHmmss-fff'))
    New-Item -ItemType Directory -Force -Path $backupRoot | Out-Null
    Copy-Item -LiteralPath $installedScript -Destination (Join-Path $backupRoot 'Export-CodexThread.py') -Force
    if (Test-Path -LiteralPath $installedPackage) {
        Copy-Item -LiteralPath $installedPackage -Destination (Join-Path $backupRoot 'codex_exporter') -Recurse -Force
    }
}
Copy-Item -LiteralPath $sourceScript -Destination $installedScript -Force
if (Test-Path -LiteralPath $installedPackage) {
    Remove-Item -LiteralPath $installedPackage -Recurse -Force
}
Copy-Item -LiteralPath $sourcePackage -Destination $installedPackage -Recurse -Force
foreach ($moduleName in $catalogModules) {
    $sourceCatalog = Join-Path $sourcePackage $moduleName
    $installedCatalog = Join-Path $installedPackage $moduleName
    if ((Get-FileHash -LiteralPath $sourceCatalog -Algorithm SHA256).Hash -cne
        (Get-FileHash -LiteralPath $installedCatalog -Algorithm SHA256).Hash) {
        throw "Installed session catalog differs from the source: $installedCatalog"
    }
}
Copy-Item -LiteralPath $sourcePathRepair -Destination $installedPathRepair -Force
Copy-Item -LiteralPath $sourceOverrides -Destination $installedOverrides -Force

$scriptLiteral = "'" + $installedScript.Replace("'", "''") + "'"
$pythonLiteral = $PythonPath.Replace("'", "''")
$helper = (Get-Content -LiteralPath $sourceHelper -Raw).Trim()
$helper = $helper.Replace("'C:\projects\CodexTools\Export-CodexThread.py'", $scriptLiteral)
$helper = $helper.Replace('__CODEX_EXPORT_PYTHON__', $pythonLiteral)
$overrideLoader = "# CodexExporter-ArchiveOverrides (v0.6.0)`r`n. '$($installedOverrides.Replace("'", "''"))'`r`n"
$helper = $helper.Replace('# <<< Codex Thread Exporter helpers <<<', $overrideLoader + '# <<< Codex Thread Exporter helpers <<<')
Set-Content -LiteralPath $installedHelper -Value $helper -Encoding utf8NoBOM

& $PythonPath -m py_compile $installedScript
if ($LASTEXITCODE -ne 0) { throw 'Installed exporter did not compile.' }

if ($InstallPackage) {
    & $PythonPath -m pip install --upgrade $repoRoot
    if ($LASTEXITCODE -ne 0) { throw 'Package installation failed; PATH was not changed.' }
}
if ($InstallTiktoken) {
    & $PythonPath -m pip install --upgrade --only-binary=:all: 'tiktoken>=0.12,<1'
    if ($LASTEXITCODE -ne 0) { throw 'Optional tiktoken installation failed.' }
}

# No PATH mutation unless explicitly requested; do it only after package installation.
$pathRepairResult = $null
if ($RepairCommandPath) {
    if (-not $InstallPackage) { throw '-RepairCommandPath requires -InstallPackage.' }
    $pathRepairResult = & $installedPathRepair -PythonPath $PythonPath
}

if ($ExportDir) {
    $resolvedExportDir = [System.IO.Path]::GetFullPath($ExportDir)
    New-Item -ItemType Directory -Force -Path $resolvedExportDir | Out-Null
    & $PythonPath $installedScript --set-default-out-dir $resolvedExportDir | Out-Null
}

if ($AppendProfile) {
    $profilePath = if ($ProfilePath) { [System.IO.Path]::GetFullPath($ProfilePath) } else { $PROFILE }
    $profileDirectory = Split-Path -Parent $profilePath
    if ($profileDirectory) { New-Item -ItemType Directory -Force -Path $profileDirectory | Out-Null }
    if (Test-Path -LiteralPath $profilePath) {
        $existing = [string](Get-Content -LiteralPath $profilePath -Raw)
    } else {
        $existing = ''
    }

    $previous = $existing
    # Remove only installer-owned late loaders; the new marked block loads current overrides last.
    $loaderPattern = "(?m)^# CodexExporter-ArchiveOverrides[^`r`n]*`r?`n[ `t]*\.[ `t]+'[^`r`n]*CodexExporter-ArchiveOverrides\.ps1'[ `t]*`r?`n?"
    $existing = [regex]::Replace($existing, $loaderPattern, '')
    $begin = '# >>> Codex Thread Exporter helpers >>>'
    $end = '# <<< Codex Thread Exporter helpers <<<'
    $pattern = '(?s)' + [regex]::Escape($begin) + '.*?' + [regex]::Escape($end)

    if ([regex]::IsMatch($existing, $pattern)) {
        $updated = [regex]::Replace($existing, $pattern, [System.Text.RegularExpressions.MatchEvaluator]{ param($m) $helper }, 1)
    } elseif ($existing.Contains('# Codex Thread Exporter PowerShell helper functions')) {
        $legacyPattern = '(?s)# Codex Thread Exporter PowerShell helper functions.*?(?=# List all functions defined in this profile script|\z)'
        # A replacement string would expand helper literals such as $_ as regex tokens.
        $updated = [regex]::Replace($existing, $legacyPattern, [System.Text.RegularExpressions.MatchEvaluator]{ param($m) $helper + "`r`n`r`n" }, 1)
    } else {
        $updated = $existing.TrimEnd() + "`r`n`r`n" + $helper.Trim() + "`r`n"
    }
    if ($updated -cne $previous) {
        if (Test-Path -LiteralPath $profilePath) {
            Copy-Item -LiteralPath $profilePath -Destination "$profilePath.codex-exporter-backup-$(Get-Date -Format yyyyMMdd-HHmmss-fff)" -Force
        }
        # Keep the preserved trailing region byte-stable across repeated installations.
        Set-Content -LiteralPath $profilePath -Value $updated -Encoding utf8NoBOM -NoNewline
    }
}

if ($InstallSkill) {
    $skillSource = Join-Path $repoRoot 'skills\codex-thread-export'
    $skillTarget = Join-Path $HOME '.agents\skills\codex-thread-export'
    if (Test-Path -LiteralPath $skillTarget) {
        if (-not $Force) {
            throw "Skill already exists: $skillTarget. Re-run with -Force to replace it."
        }
        Remove-Item -LiteralPath $skillTarget -Recurse -Force
    }
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $skillTarget) | Out-Null
    Copy-Item -LiteralPath $skillSource -Destination $skillTarget -Recurse -Force
}

# A successful pip install does not prove that an unqualified command resolves to it.
$consoleResolution = $null
if ($InstallPackage -and $env:OS -eq 'Windows_NT') {
    $selectedVersion = (& $PythonPath $installedScript --version | Out-String).Trim()
    $resolvedCommand = Get-Command codex-export -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($resolvedCommand) {
        $resolvedVersion = (& $resolvedCommand.Source --version | Out-String).Trim()
        $consoleResolution = [pscustomobject]@{ Path = $resolvedCommand.Source; Version = $resolvedVersion }
        if ($resolvedVersion -cne $selectedVersion) {
            Write-Warning "codex-export still resolves to '$($resolvedCommand.Source)' ($resolvedVersion), not $selectedVersion. Reinstall with -InstallPackage -RepairCommandPath."
        }
    }
}

[pscustomobject]@{
    Version = (& $PythonPath $installedScript --version | Out-String).Trim()
    Python = $PythonPath
    InstalledScript = $installedScript
    ProfileUpdated = [bool]$AppendProfile
    SkillInstalled = [bool]$InstallSkill
    PackageInstalled = [bool]$InstallPackage
    CommandPathRepaired = [bool]$RepairCommandPath
    PathRepair = $pathRepairResult
    ConsoleResolution = $consoleResolution
    Tokenizer = (& $PythonPath $installedScript --tokenizer-info --tokenizer auto | Out-String).Trim()
}
