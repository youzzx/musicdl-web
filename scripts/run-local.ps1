# 本地跑 MusicDL Web（Windows，Node.js 20+）
#   powershell -ExecutionPolicy Bypass -File scripts\run-local.ps1

param(
    [int]$Port = 3000,
    [string]$HostAddress = "127.0.0.1",
    [string]$Remote = "",
    [string]$OutputDir = ""
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
Set-Location $RepoRoot

if (-not (Test-Path (Join-Path $RepoRoot "node_modules"))) {
    npm install --omit=dev
}

$env:MUSICDL_HOST = $HostAddress
$env:MUSICDL_PORT = "$Port"
$env:PORT = "$Port"
if ($OutputDir) {
    $env:MUSICDL_OUTPUT = $OutputDir
} else {
    $env:MUSICDL_OUTPUT = Join-Path $RepoRoot "downloads"
}
$env:MUSICDL_CACHE = Join-Path $RepoRoot ".cache"
if ($Remote) { $env:MUSICDL_REMOTE = $Remote } else { Remove-Item Env:MUSICDL_REMOTE -ErrorAction SilentlyContinue }

$mode = if ($Remote) { "远端搜索 $Remote" } else { "本地搜索" }
Write-Host "启动 http://${HostAddress}:${Port}（$mode）" -ForegroundColor Green
& node server.js
