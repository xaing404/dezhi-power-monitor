<#
.SYNOPSIS
    构建「内置本机配置」的私有 Docker 镜像，并导出为可离线分发的 tar。

.DESCRIPTION
    与公开的 scripts/build-image.ps1 不同，本脚本会把当前仓库的
    config.yaml 与 .env 原样复制进镜像，因此产物含真实房间编码、
    QQ 邮箱授权码与收件人，仅限本人使用。

    流程：
      1. 校验 Docker 与必需文件；
      2. 只把运行所需文件复制到 dist/private-context-<随机值>（白名单，不整仓打包）；
      3. 可选 -IncludeToken：从 .state/token.json 解出 token 写入镜像内 .env；
      4. docker build → 启动自检 → docker save 导出 tar + SHA256。

    产物：
      dist/dezhi-electricity-<版本>-private.tar
      dist/dezhi-electricity-<版本>-private.tar.sha256

    严禁把 dist/、镜像 tar 或本脚本产物上传到 GitHub、Gitee、
    任何公开仓库或镜像仓库（docker push）。

.EXAMPLE
    .\scripts\build-private-image.ps1

.EXAMPLE
    .\scripts\build-private-image.ps1 -IncludeToken

.EXAMPLE
    .\scripts\build-private-image.ps1 -Platform linux/arm64 -PipIndexUrl https://pypi.tuna.tsinghua.edu.cn/simple
#>
param(
    [string]$Tag = "dezhi-electricity:1.8.3-dashboard-private",
    [string]$OutputDir = "dist",
    [string]$Platform = "",
    [string]$PipIndexUrl = "",
    [switch]$IncludeToken,
    [switch]$NoCache,
    [switch]$KeepContext
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

function Write-Utf8NoBom {
    param([string]$Path, [string[]]$Lines)
    $utf8 = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllLines($Path, $Lines, $utf8)
}

# docker 把进度写到 stderr；Windows PowerShell 5.1 在 $ErrorActionPreference="Stop" 下
# 会把第一行 stderr 当 NativeCommandError 抛出，脚本直接中断（镜像其实还在后台构建完）。
# 统一走这个包装：局部把 EAP 调回 Continue，只按 $LASTEXITCODE 判成败。
function Invoke-Native {
    param([string]$FilePath, [string[]]$Arguments, [switch]$Capture)
    $previous = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        if ($Capture) {
            $output = & $FilePath @Arguments 2>&1
            return [pscustomobject]@{
                Code   = $LASTEXITCODE
                Output = (($output | Out-String) -replace "`r`n", "`n").Trim()
            }
        }
        & $FilePath @Arguments 2>&1 | ForEach-Object { Write-Host $_ }
        return [pscustomobject]@{ Code = $LASTEXITCODE; Output = "" }
    } finally {
        $ErrorActionPreference = $previous
    }
}

# ---------------------------------------------------------------- 1. 静态校验
$required = @("Dockerfile.private", "cli.py", "requirements.txt", "config.yaml", ".env")
$missing = $required | Where-Object { -not (Test-Path -LiteralPath $_ -PathType Leaf) }
if (-not (Test-Path -LiteralPath "dezhi" -PathType Container)) { $missing += "dezhi/" }
if ($missing) {
    throw "缺少必需文件：$($missing -join ', ')。私有镜像必须带上本机 config.yaml 与 .env。"
}
Write-Host "[1/6] 必需文件齐全：$($required -join ', ')、dezhi/"

$docker = (Get-Command docker -ErrorAction SilentlyContinue).Source
if (-not $docker) {
    $known = @(
        (Join-Path $env:LOCALAPPDATA "Programs\DockerDesktop\resources\bin\docker.exe"),
        "C:\Program Files\Docker\Docker\resources\bin\docker.exe"
    ) | Where-Object { Test-Path -LiteralPath $_ }
    if ($known) { $docker = $known[0] }
}
if (-not $docker) {
    throw "未找到 docker。请先安装并启动 Docker Desktop / Docker Engine，再执行本脚本。"
}
Write-Host "      docker: $docker"

# ---------------------------------------------------------------- 2. 组装上下文
$outputPath = if ([System.IO.Path]::IsPathRooted($OutputDir)) { $OutputDir } else { Join-Path $root $OutputDir }
New-Item -ItemType Directory -Path $outputPath -Force | Out-Null
$outputPath = (Resolve-Path -LiteralPath $outputPath).ProviderPath
$stageName = "private-context-" + [guid]::NewGuid().ToString("N")
$staging = Join-Path $outputPath $stageName
New-Item -ItemType Directory -Path $staging | Out-Null
try {
    Copy-Item -LiteralPath "cli.py" -Destination $staging
    Copy-Item -LiteralPath "requirements.txt" -Destination $staging
    Copy-Item -LiteralPath "config.yaml" -Destination $staging
    Copy-Item -LiteralPath ".env" -Destination $staging
    Copy-Item -LiteralPath "Dockerfile.private" -Destination (Join-Path $staging "Dockerfile")
    $stagedPkg = Join-Path $staging "dezhi"
    New-Item -ItemType Directory -Path $stagedPkg | Out-Null
    Get-ChildItem -LiteralPath "dezhi" -File -Filter "*.py" | Copy-Item -Destination $stagedPkg
    Write-Host "[2/6] 构建上下文已生成：$staging（白名单：cli.py / dezhi/ / requirements.txt / config.yaml / .env）"

    # ---------------------------------------------------------------- 3. 可选内置 token
    $stagedEnv = Join-Path $staging ".env"
    $includedToken = $false
    if ($IncludeToken) {
        $tokenFile = ".state/token.json"
        $token = ""
        if (Test-Path -LiteralPath $tokenFile -PathType Leaf) {
            $pythonExe = (Get-Command python -ErrorAction SilentlyContinue).Source
            if (-not $pythonExe) { $pythonExe = (Get-Command py -ErrorAction SilentlyContinue).Source }
            if (-not $pythonExe) {
                Write-Warning "未找到 python，跳过 token 内置；请在运行时通过 -e DEZHI_TOKEN=... 注入。"
            } else {
                $helper = Join-Path $outputPath "_extract_token.py"
                $code = @'
import base64
import json
import os
import sys

# 脚本位于 dist/ 时，sys.path[0] 不是仓库根目录，需要显式补上
sys.path.insert(0, os.getcwd())

from dezhi import secure

with open(".state/token.json", encoding="utf-8") as fh:
    data = json.load(fh)
token = (data.get("token") or "").strip()
if not token and data.get("enc") == "dpapi" and data.get("blob"):
    raw = secure.unprotect(base64.b64decode(data["blob"]), b"dezhi-token-v1")
    if raw:
        token = raw.decode("utf-8").strip()
if not token:
    sys.exit(3)
print(token)
'@
                Write-Utf8NoBom -Path $helper -Lines ($code -split "`r?`n")
                try {
                    # 必须走 Invoke-Native：PowerShell 5.1 在 $ErrorActionPreference="Stop" 下
                    # 会把 python 写到 stderr 的任意一行当 NativeCommandError 抛出，
                    # 于是「DPAPI 解不出 → sys.exit(3)」这种正常分支也会中断整个构建。
                    $res = Invoke-Native $pythonExe @($helper) -Capture
                    if ($res.Code -eq 0) {
                        $token = ($res.Output -split "`n" | Select-Object -First 1)
                        if ($token) { $token = $token.Trim() }
                    }
                } finally {
                    Remove-Item -LiteralPath $helper -Force -ErrorAction SilentlyContinue
                }
            }
        } else {
            Write-Warning "未找到 .state/token.json，跳过 token 内置；请在运行时通过 -e DEZHI_TOKEN=... 注入。"
        }

        $token = "$token".Trim()
        if ($token.Length -ge 8) {
            $lines = @(Get-Content -LiteralPath $stagedEnv -Encoding UTF8 |
                Where-Object { $_ -notmatch '^\s*DEZHI_TOKEN\s*=' })
            $lines += ""
            $lines += "DEZHI_TOKEN=$token"
            Write-Utf8NoBom -Path $stagedEnv -Lines $lines
            $includedToken = $true
            Write-Host "[3/6] 已内置 token：$($token.Substring(0, 6))...（长度 $($token.Length)）"
        } else {
            Write-Warning "[3/6] token 解出失败（可能是其他 Windows 用户加密的 DPAPI 密文）。镜像仍会构建，但首次运行需 -e DEZHI_TOKEN=..."
        }
    } else {
        Write-Host "[3/6] 未指定 -IncludeToken：不内置 token，运行时需通过 -e DEZHI_TOKEN=... 注入"
    }

    $hasTokenInEnv = (Get-Content -LiteralPath $stagedEnv -Encoding UTF8 |
        Where-Object { $_ -match '^\s*DEZHI_TOKEN\s*=\s*\S' } | Select-Object -First 1) -ne $null
    if ($hasTokenInEnv -and -not $includedToken) {
        Write-Host "      检测到 .env 已包含 DEZHI_TOKEN，将随镜像一并打入"
    }

    # ---------------------------------------------------------------- 4. 构建
    $buildArgs = @("build", "-t", $Tag)
    if ($Platform) { $buildArgs += @("--platform", $Platform) }
    if ($PipIndexUrl) { $buildArgs += @("--build-arg", "PIP_INDEX_URL=$PipIndexUrl") }
    if ($NoCache) { $buildArgs += "--no-cache" }
    $buildArgs += $staging

    Write-Host "[4/6] docker $($buildArgs -join ' ')"
    $build = Invoke-Native $docker $buildArgs
    if ($build.Code -ne 0) {
        throw "docker build 失败（exit $($build.Code)）。"
    }

    # 启动自检：只跑 --help，不访问网络、不落库。
    # 交叉架构（如 amd64 机器构建 arm64 镜像）可能因缺少模拟器失败，故只告警不阻断导出。
    $smoke = Invoke-Native $docker @("run", "--rm", $Tag, "--help") -Capture
    if ($smoke.Code -ne 0) {
        Write-Warning "[5/6] 启动自检未通过（exit $($smoke.Code)），常见原因是目标架构与当前机器不一致："
        Write-Warning $smoke.Output
    } else {
        Write-Host "[5/6] 启动自检通过：docker run --rm $Tag --help"
    }

    # ---------------------------------------------------------------- 5. 导出
    $tarName = (($Tag -replace '[:/\\]', '-') + ".tar")
    $tarPath = Join-Path $outputPath $tarName
    if (Test-Path -LiteralPath $tarPath) { Remove-Item -LiteralPath $tarPath -Force }
    Write-Host "[6/6] docker save -o $tarPath $Tag"
    $save = Invoke-Native $docker @("save", "-o", $tarPath, $Tag)
    if ($save.Code -ne 0) { throw "docker save 失败（exit $($save.Code)）" }

    $hash = (Get-FileHash -LiteralPath $tarPath -Algorithm SHA256).Hash.ToLower()
    $hashFile = "$tarPath.sha256"
    [System.IO.File]::WriteAllText($hashFile, "$hash  $tarName`n", (New-Object System.Text.ASCIIEncoding))
    $sizeMb = [math]::Round((Get-Item -LiteralPath $tarPath).Length / 1MB, 1)

} finally {
    if (-not $KeepContext -and (Test-Path -LiteralPath $staging)) {
        $resolved = (Resolve-Path -LiteralPath $staging).ProviderPath
        if (($resolved -ne (Join-Path $outputPath $stageName)) -or
            ((Get-Item -LiteralPath $resolved).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw "暂存路径异常，已跳过清理"
        }
        Remove-Item -LiteralPath $resolved -Recurse -Force
    }
}

Write-Host ""
Write-Host "构建与导出完成"
Write-Host "  镜像标签 : $Tag"
Write-Host "  导出文件 : $tarPath（$sizeMb MB）"
Write-Host "  校验文件 : $hashFile"
Write-Host "  SHA256   : $hash"
Write-Host ""
Write-Host "下一步："
Write-Host "  1) 把 tar 与 .sha256 一起拷到目标机器（不要走公开链接）；"
Write-Host "  2) docker load -i `"$tarName`"；"
Write-Host "  3) 首次运行见 docs/09-私有镜像打包与导入.md。"
if (-not $hasTokenInEnv -and -not $includedToken) {
    Write-Host "  提醒：镜像未内置 token，docker run 时必须加 -e DEZHI_TOKEN=..."
}
Write-Host ""
Write-Warning "镜像内含真实房间编码、邮箱授权码与收件人：严禁 docker push 或上传任何公开仓库。"
if ($KeepContext) {
    Write-Warning "已保留构建上下文 $staging，其中的 .env 是明文配置，用完请手动删除。"
}
