# 构建德智用电监控镜像。本机无 Docker 时不要执行，文件交付即可。
#
#   .\scripts\build-image.ps1
#   .\scripts\build-image.ps1 -Tag dezhi-electricity:dev -NoCache
param(
    [string]$Tag = "dezhi-electricity:1.4.0",
    [switch]$NoCache
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

$required = @(
    "Dockerfile",
    ".dockerignore",
    "docker-compose.yaml",
    ".env.example",
    "requirements.txt"
)
$missing = $required | Where-Object { -not (Test-Path -LiteralPath $_) }
if ($missing) {
    throw "缺少交付文件：$($missing -join ', ')"
}
Write-Host "[1/2] 静态校验通过：$($required -join ', ')"

if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    throw "未找到 docker。请在有 Docker 的机器上执行，或仅交付文件供他人构建。"
}

$dockerArgs = @("build", "-t", $Tag)
if ($NoCache) { $dockerArgs += "--no-cache" }
$dockerArgs += "."

Write-Host "[2/2] docker $($dockerArgs -join ' ')"
& docker @dockerArgs
if ($LASTEXITCODE -ne 0) {
    throw "docker build 失败（exit $LASTEXITCODE）"
}
Write-Host "镜像构建完成：$Tag"
