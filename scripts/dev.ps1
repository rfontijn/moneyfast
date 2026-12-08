<#
.SYNOPSIS
    Build and run the local ScalpAI development environment with Docker Compose.

.DESCRIPTION
    up       (default) Build the images, start db, backend and frontend, wait until every
             service is healthy, apply the Alembic migrations and print the local URLs.
    down     Stop and remove the containers. The database volume is kept.
    restart  down, then up.
    migrate  Apply the Alembic migrations to the running database.
    logs     Follow the logs of all services (Ctrl+C to stop following).
    status   Show the services and their health.

    By default the development override is used (code mounts, Uvicorn reload, dotnet watch).
    With -Runtime only docker-compose.yml is used: the runtime images without mounts.

    A missing .env is created from .env.example with a generated PostgreSQL user and password.
    An existing .env is never read, changed or printed by this script; Compose reads it.
    Live trading, paper trading and the admin UI keep their defaults (off) unless .env enables them.

.EXAMPLE
    .\scripts\dev.ps1
    .\scripts\dev.ps1 -Runtime
    .\scripts\dev.ps1 logs
    .\scripts\dev.ps1 down
#>
[CmdletBinding()]
param(
    [Parameter(Position = 0)]
    [ValidateSet('up', 'down', 'restart', 'migrate', 'logs', 'status')]
    [string]$Command = 'up',

    # Use only docker-compose.yml (runtime images) instead of the development override.
    [switch]$Runtime,

    # Start without rebuilding the images.
    [switch]$NoBuild,

    # Do not apply the Alembic migrations after startup.
    [switch]$NoMigrate
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$root = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $root

function Invoke-Compose {
    param([string[]]$Arguments)
    $files = @('-f', 'docker-compose.yml')
    if (-not $Runtime) {
        $files += @('-f', 'docker-compose.override.yml')
    }
    & docker compose @files @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "docker compose $($Arguments -join ' ') failed with exit code $LASTEXITCODE."
    }
}

function Assert-Docker {
    if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
        throw 'Docker CLI not found. Install Docker Desktop and restart the terminal.'
    }
    & docker info --format '{{.ServerVersion}}' *> $null
    if ($LASTEXITCODE -ne 0) {
        throw 'Docker is not running. Start Docker Desktop and try again.'
    }
}

function New-RandomHex {
    param([int]$Bytes)
    $buffer = New-Object byte[] $Bytes
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try { $rng.GetBytes($buffer) } finally { $rng.Dispose() }
    return -join ($buffer | ForEach-Object { $_.ToString('x2') })
}

function Initialize-EnvFile {
    $envFile = Join-Path $root '.env'
    if (Test-Path -LiteralPath $envFile) {
        return
    }
    $example = Join-Path $root '.env.example'
    if (-not (Test-Path -LiteralPath $example)) {
        throw '.env.example not found; cannot create .env.'
    }
    $user = 'scalpai_' + (New-RandomHex -Bytes 4)
    $password = New-RandomHex -Bytes 32
    $lines = Get-Content -LiteralPath $example | ForEach-Object {
        if ($_ -match '^POSTGRES_USER=\s*$') { "POSTGRES_USER=$user" }
        elseif ($_ -match '^POSTGRES_PASSWORD=\s*$') { "POSTGRES_PASSWORD=$password" }
        else { $_ }
    }
    # UTF-8 without BOM, which Compose reads reliably.
    [System.IO.File]::WriteAllLines($envFile, [string[]]$lines, (New-Object System.Text.UTF8Encoding $false))
    Write-Host 'Created .env from .env.example with a generated PostgreSQL user and password.'
    Write-Host 'The credentials are only stored in .env (git-ignored); they are not shown here.'
}

function Invoke-Migrations {
    Write-Host 'Applying Alembic migrations...'
    Invoke-Compose @('exec', '-T', 'backend', 'python', '-m', 'alembic', 'upgrade', 'head')
    Invoke-Compose @('exec', '-T', 'backend', 'python', '-m', 'alembic', 'current')
}

function Start-Environment {
    Initialize-EnvFile
    $arguments = @('up', '--detach', '--wait')
    if (-not $NoBuild) {
        $arguments += '--build'
    }
    Write-Host ("Starting the {0} environment..." -f ($(if ($Runtime) { 'runtime' } else { 'development' })))
    try {
        Invoke-Compose $arguments
    }
    catch {
        Write-Host 'Startup failed or a service did not become healthy. Status and recent logs:' -ForegroundColor Yellow
        Invoke-Compose @('ps')
        Invoke-Compose @('logs', '--tail', '40')
        throw
    }
    if (-not $NoMigrate) {
        Invoke-Migrations
    }
    Invoke-Compose @('ps')
    Write-Host ''
    Write-Host 'Ready:' -ForegroundColor Green
    Write-Host '  Frontend  http://127.0.0.1:5157  (or FRONTEND_PORT from .env)'
    Write-Host '  Backend   http://127.0.0.1:8000  (or BACKEND_PORT; /docs only in development)'
    Write-Host '  Logs      .\scripts\dev.ps1 logs     Stop  .\scripts\dev.ps1 down'
}

Assert-Docker

switch ($Command) {
    'up' { Start-Environment }
    'down' { Invoke-Compose @('down') }
    'restart' { Invoke-Compose @('down'); Start-Environment }
    'migrate' { Invoke-Migrations }
    'logs' { Invoke-Compose @('logs', '--follow', '--tail', '100') }
    'status' { Invoke-Compose @('ps') }
}

