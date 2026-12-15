param(
    [switch]$SetupVSCode,
    [switch]$SkipInit,
    [string]$ApiKey = $env:OPENROUTER_API_KEY,
    [int]$Port = 8787
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
Set-Location $RepoRoot

Write-Host "=== OpenRouter Token Factory (ortf) Launcher ===" -ForegroundColor Cyan

if (-not (Test-Path ".venv\Scripts\python.exe")) {
    Write-Host "[1/4] Creating Python virtual environment (.venv)..." -ForegroundColor Yellow
    python -m venv .venv
}

Write-Host "[2/4] Installing / updating ortf..." -ForegroundColor Yellow
.\.venv\Scripts\python.exe -m pip install --quiet --upgrade pip
.\.venv\Scripts\python.exe -m pip install --quiet -e .

$OrtfConfig = Join-Path $env:USERPROFILE ".ortf\config.yaml"
if (-not $SkipInit -and -not (Test-Path $OrtfConfig)) {
    Write-Host "[3/4] Running first-time ortf init..." -ForegroundColor Yellow
    if ($ApiKey) {
        .\.venv\Scripts\ortf.exe init --api-key $ApiKey
    } else {
        .\.venv\Scripts\ortf.exe init --show-input
    }
} else {
    Write-Host "[3/4] Existing ~/.ortf/config.yaml found; skipping init." -ForegroundColor Green
}

if ($SetupVSCode) {
    Write-Host "[3b] Configuring VS Code chatLanguageModels.json..." -ForegroundColor Yellow
    .\.venv\Scripts\ortf.exe setup vscode --apply
}

Write-Host "[4/4] Starting ORTF proxy on http://127.0.0.1:$Port ..." -ForegroundColor Green
Write-Host "      Usage Dashboard: http://127.0.0.1:$Port/" -ForegroundColor Cyan
Write-Host "      Web Chat UI:     http://127.0.0.1:$Port/chat" -ForegroundColor Cyan
.\.venv\Scripts\ortf.exe serve --port $Port
