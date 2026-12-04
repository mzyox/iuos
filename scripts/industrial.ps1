param(
    [ValidateSet('Start','Stop','Status','Seed','ResetMaterials','ResetShift','InstallMes')]
    [string]$Action = 'Start',
    [string]$PythonExe = $env:IUOS_PYTHON,
    [string]$Config = 'iuos.toml',
    [string]$Scenario,
    [string]$CompilerDir,
    [switch]$SeedOpenPlcSnapshot
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$compose = @('compose', '--file', (Join-Path $root 'deploy\compose.yml'))
$configFile = if ([IO.Path]::IsPathRooted($Config)) { $Config } else { Join-Path $root $Config }
$runtimeSettings = @{}
if (Test-Path -LiteralPath $configFile -PathType Leaf) {
    $inRuntime = $false
    foreach ($line in (Get-Content -LiteralPath $configFile -Encoding UTF8)) {
        if ($line -match '^\s*\[([^\]]+)\]') { $inRuntime = $Matches[1].Trim() -eq 'runtime' }
        elseif ($inRuntime -and $line -match '^\s*(planning_model|automotive_scenario|compose_project|compose_override|compose_env_file)\s*=\s*"([^"]+)"') {
            $runtimeSettings[$Matches[1]] = $Matches[2]
        }
    }
}
$project = if ($runtimeSettings.compose_project) { $runtimeSettings.compose_project } else { $env:IUOS_NATIVE_COMPOSE_PROJECT }
$configuredCompose = $runtimeSettings.compose_override -or $runtimeSettings.compose_env_file
foreach ($setting in @('compose_override', 'compose_env_file')) {
    if ($path = $runtimeSettings[$setting]) {
        if (-not [IO.Path]::IsPathRooted($path)) { $path = Join-Path (Split-Path -Parent $configFile) $path }
        $flag = if ($setting -eq 'compose_override') { '--file' } else { '--env-file' }
        $compose += @($flag, $path)
    }
}
$planningServices = @()
if ($runtimeSettings.planning_model -eq 'automotive-sequence' -or
        (-not $runtimeSettings.planning_model -and $runtimeSettings.automotive_scenario)) {
    $planningServices = @('erpnext', 'erpnext-worker', 'frepple')
}

function Resolve-ConfiguredProject {
    param([string]$ConfigPath)
    $full = if ([IO.Path]::IsPathRooted($ConfigPath)) { $ConfigPath } else { Join-Path $root $ConfigPath }
    if (-not (Test-Path -LiteralPath $full -PathType Leaf)) { return $null }
    $section = ''
    $port = $null
    foreach ($line in (Get-Content -LiteralPath $full -Encoding UTF8)) {
        if ($line -match '^\s*\[([^\]]+)\]') { $section = $Matches[1].Trim() }
        elseif ($section -eq 'erpnext' -and $line -match '^\s*base_url\s*=\s*"https?://[^:"]+:(\d+)') {
            $port = $Matches[1]; break
        }
    }
    if (-not $port) { return $null }
    foreach ($row in (Invoke-Docker ps --all --format '{{.Ports}}|{{.Labels}}')) {
        $ports, $labels = $row -split '\|', 2
        if ($ports -match "(?:^|[:,])$port->" -and $labels -match '(?:^|,)com\.docker\.compose\.project=([^,]+)') {
            return $Matches[1]
        }
    }
    return $null
}

function Invoke-Docker {
    & docker @args
    if ($LASTEXITCODE -ne 0) { throw "Docker exited with code $LASTEXITCODE." }
}

function Test-DockerReady {
    $ErrorActionPreference = 'Continue'
    & docker info --format '{{.ServerVersion}}' 2>$null | Out-Null
    return $LASTEXITCODE -eq 0
}

function Start-DockerDesktop {
    if (Test-DockerReady) { return }
    $candidates = @(
        (Join-Path $env:LOCALAPPDATA 'Programs\DockerDesktop\Docker Desktop.exe'),
        (Join-Path $env:ProgramFiles 'Docker\Docker\Docker Desktop.exe')
    )
    $desktop = $candidates | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
    if (-not $desktop) { throw 'Docker Desktop is required with its Linux containers engine.' }
    Start-Process -FilePath $desktop -ArgumentList '--minimized' -WindowStyle Hidden
    $deadline = [DateTime]::UtcNow.AddMinutes(3)
    do {
        Start-Sleep -Seconds 2
        if (Test-DockerReady) { return }
    } while ([DateTime]::UtcNow -lt $deadline)
    throw 'Docker Desktop did not become ready. Check that this user can access its Linux engine.'
}

function Get-ExistingContainers {
    if (-not $project) { return }
    $format = '{{.ID}}|{{.Labels}}|{{.State}}'
    foreach ($row in (Invoke-Docker ps --all --filter "label=com.docker.compose.project=$project" --format $format)) {
        $id, $labels, $state = $row -split '\|', 3
        if ($labels -notmatch '(?:^|,)com\.docker\.compose\.oneoff=true(?:,|$)' -and
            $labels -notmatch '(?:^|,)com\.docker\.compose\.service=(?:erpnext-init|create-site|configurator)(?:,|$)') {
            $service = if ($labels -match '(?:^|,)com\.docker\.compose\.service=([^,]+)') { $Matches[1] } else { '' }
            $cfg = if ($labels -match '(?:^|,)com\.docker\.compose\.project\.config_files=([^,]+)') { $Matches[1] } else { '' }
            [pscustomobject]@{ Id = $id; State = $state; Service = $service; ConfigFile = $cfg }
        }
    }
}

function Get-ExpectedServices($composeArgs) {
    $init = @('erpnext-init', 'create-site', 'configurator')
    @(Invoke-Docker @composeArgs config --no-interpolate --services | ForEach-Object { $_.Trim() } |
        Where-Object { $_ -and $_ -notin $init })
}

function Start-Stack($existing) {
    $targetCompose = @($compose)
    $existingConfig = $existing | Where-Object { $_.ConfigFile -and (Test-Path -LiteralPath $_.ConfigFile -PathType Leaf) } |
        Select-Object -First 1 -ExpandProperty ConfigFile
    if ($existingConfig -and -not $configuredCompose -and -not $planningServices.Count) {
        $targetCompose = @('compose', '--file', $existingConfig)
        if ($project) { $targetCompose += @('--project-name', $project) }
    }
    if (-not $existing.Count) {
        Invoke-Docker @targetCompose up -d @planningServices
        return
    }
    $present = @($existing | ForEach-Object Service | Where-Object { $_ })
    if ($planningServices.Count) {
        $expected = @($planningServices + 'erpnext-backend' + 'erpnext-websocket' + 'erpnext-db' +
            'erpnext-cache' + 'erpnext-queue' + 'frepple-db')
    } else {
        $expected = @(Get-ExpectedServices $targetCompose)
    }
    $missing = @($expected | Where-Object { $_ -notin $present })
    if ($missing.Count) {
        Invoke-Docker @targetCompose up -d --no-recreate @planningServices
        return
    }
    $stopped = @($existing | Where-Object {
        $_.State -in @('created','exited') -and (-not $planningServices.Count -or $_.Service -in $expected)
    } | ForEach-Object Id)
    if ($stopped.Count) { Invoke-Docker start @stopped }
}

function Invoke-Bootstrap($mode) {
    $executable = $PythonExe
    if (-not $executable) {
        $executable = Join-Path $env:APPDATA 'uv\python\cpython-3.13-windows-x86_64-none\python.exe'
        if (-not (Test-Path -LiteralPath $executable)) { $executable = 'python' }
    }
    $bootstrapArgs = @('--config', $Config) + $mode
    if ($CompilerDir) { $bootstrapArgs += @('--compiler-dir', $CompilerDir) }
    & $executable -B (Join-Path $root 'deploy\bootstrap\seed_stack.py') @bootstrapArgs
    if ($LASTEXITCODE -ne 0) { throw "Native bootstrap exited with code $LASTEXITCODE." }
}

Push-Location -LiteralPath $root
try {
    if ($Action -in @('ResetMaterials', 'ResetShift')) {
        $mode = @(if ($Action -eq 'ResetShift') { '--reset-dispatches' } else { '--reset-materials' })
        if ($Scenario) { $mode += $Scenario }
        Invoke-Bootstrap $mode
        return
    }
    if (-not (Get-Command docker -ErrorAction SilentlyContinue)) { throw 'Docker CLI is required.' }
    if ($Action -in @('Start','Seed','InstallMes')) { Start-DockerDesktop }
    elseif (-not (Test-DockerReady)) { throw 'Docker Desktop is unavailable.' }

    if (-not $project) { $project = Resolve-ConfiguredProject $Config }
    if ($project) { $compose += @('--project-name', $project) }

    $existing = @(Get-ExistingContainers)
    switch ($Action) {
        'Start' { Start-Stack $existing }
        'InstallMes' {
            $services = @('erpnext-backend', 'erpnext-worker')
            if ($existing.Service -contains 'erpnext-scheduler') { $services += 'erpnext-scheduler' }
            Invoke-Docker @compose up -d --no-deps @services
            Invoke-Docker @compose exec -T erpnext-backend sh -ec 'grep -qx iuos_mes sites/apps.txt || echo iuos_mes >> sites/apps.txt'
            Invoke-Docker @compose exec -T erpnext-backend bench --site frontend install-app iuos_mes
            Invoke-Docker @compose exec -T erpnext-backend bench --site frontend execute iuos_mes.report_locks.install
            Invoke-Docker @compose exec -T erpnext-backend bench --site frontend clear-cache
            Invoke-Bootstrap @('--install-mes')
            Invoke-Docker @compose restart @services
        }
        'Stop' {
            if ($existing.Count) {
                $running = @($existing | Where-Object { $_.State -in @('running','restarting') } | ForEach-Object Id)
                if ($running.Count) { Invoke-Docker stop @running }
            } else { Invoke-Docker @compose stop }
        }
        'Status' {
            if ($existing.Count) {
                Invoke-Docker ps --all --filter "label=com.docker.compose.project=$project"
            } else { Invoke-Docker @compose ps --all }
        }
        'Seed' {
            if ($SeedOpenPlcSnapshot) { $mode = @('--seed-openplc-snapshot') }
            elseif ($Scenario) { $mode = @('--seed-scenario', $Scenario) }
            else { $mode = @('--seed-scenario') }
            Invoke-Bootstrap $mode
        }
    }
} finally {
    Pop-Location
}
