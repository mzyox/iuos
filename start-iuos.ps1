param(
    [switch]$SkipDocker = $false,
    [switch]$NoDesktop = $false,
    [switch]$WaitDocker = $false,
    [switch]$Wait = $false
)

$ErrorActionPreference = 'Stop'
$V2Root = $PSScriptRoot
$Industrial = Join-Path $V2Root 'scripts\industrial.ps1'
$DockerLog = Join-Path $V2Root '.tmp\docker-boot.log'
# Use the kernel's profile parser. Saved credentials never enter the launcher environment.
$env:IUOS_ROOT = $V2Root
if (-not $env:IUOS_PYTHON) {
    $env:IUOS_PYTHON = (Get-Command python.exe -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
}
$check = @'
import sys
from pathlib import Path
root = Path(sys.argv[1])
sys.path.insert(0, str(root / 'kernel'))
try:
    from iuos.app.config import load_config, read_adapter_credentials
    config = root / 'iuos.toml'
    read_adapter_credentials(load_config(config if config.is_file() else root / 'iuos.toml.example'))
except Exception:
    sys.exit(1)
'@
& $env:IUOS_PYTHON -I -B -c $check $V2Root
if ($LASTEXITCODE -ne 0) {
    throw 'Check IUOS_PYTHON, runtime TOML and selected connections file (readable JSON, matching service URLs).'
}

function Start-NativeIndustrialStack {
    param([bool]$Synchronous)
    if ($Synchronous) {
        Write-Host '[IUOS v2] Starting Docker Desktop and native industrial containers...' -ForegroundColor Cyan
        & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $Industrial -Action Start
        if ($LASTEXITCODE -ne 0) {
            throw "Failed to start native Docker industrial stack (exit $LASTEXITCODE)."
        }
        return
    }
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $DockerLog) | Out-Null
    $scriptPath = $Industrial.Replace("'", "''")
    $logPath = $DockerLog.Replace("'", "''")
    $dockerCmd = "& '$scriptPath' -Action Start *>> '$logPath'"
    $encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($dockerCmd))
    Start-Process -FilePath 'powershell.exe' -ArgumentList @(
        '-NoProfile', '-ExecutionPolicy', 'Bypass', '-EncodedCommand', $encoded
    ) -WorkingDirectory $V2Root -WindowStyle Hidden | Out-Null
}

if ($WaitDocker -and -not $SkipDocker) {
    Start-NativeIndustrialStack -Synchronous $true
}

$appProc = $null
if (-not $NoDesktop) {
    Write-Host '[IUOS v2] Launching IUOS.exe (kernel and DeepSeek Harness SDK)...' -ForegroundColor Green
    $appProc = Start-Process -FilePath (Join-Path $V2Root 'IUOS.exe') -WorkingDirectory $V2Root -WindowStyle Normal -PassThru
}

if (-not $SkipDocker -and -not $WaitDocker) {
    Write-Host '[IUOS v2] Starting native containers in background (.tmp\docker-boot.log)...' -ForegroundColor Cyan
    Start-NativeIndustrialStack -Synchronous $false
}

if ($Wait -and $null -ne $appProc) {
    $appProc.WaitForExit()
    exit $appProc.ExitCode
}
exit 0
