<#
.SYNOPSIS
    就地更新 DSA（CV Edition）：只替换程序文件，绝不动 .env 与 data\。

.DESCRIPTION
    为什么不用安装包直接升级：
      1) 旧版卸载器会先跑一遍，而本项目的数据库与 .env 就在安装目录里，
         卸载器会把整个安装目录清空 —— 等于升级一次丢一次数据；
      2) 安装器的静默模式在已有安装的机器上会卡到超时（退出码 2）。
    所以更新走「下载安装包 → 7-Zip 解出程序 → 覆盖 app.asar 与 backend」这条路。

.PARAMETER InstallDir
    安装目录。默认从注册表 InstallLocation 读，读不到就用 D:\dsa\Daily。

.PARAMETER Force
    版本相同也重新覆盖（用于修复损坏的安装）。

.PARAMETER CheckOnly
    只检查是否有新版本，不下载不替换。

.PARAMETER NoRestart
    更新完成后不自动启动应用。

.EXAMPLE
    .\update-dsa.ps1 -CheckOnly
    .\update-dsa.ps1
#>
[CmdletBinding()]
param(
    [string]$InstallDir = '',
    [string]$InstallerPath = '',
    [switch]$Force,
    [switch]$CheckOnly,
    [switch]$NoRestart
)

$ErrorActionPreference = 'Stop'
$Repo = 'Calvin-Vollerei/daily_stock_analysis_cv_edition'
$AppExeName = 'Daily Stock Analysis.exe'
$LogDir = Join-Path $env:TEMP 'dsa-update'
$null = New-Item -ItemType Directory -Force -Path $LogDir
$LogFile = Join-Path $LogDir ('update-{0}.log' -f (Get-Date -Format 'yyyyMMdd-HHmmss'))

function Write-Log([string]$Message) {
    $line = '{0} {1}' -f (Get-Date -Format 'HH:mm:ss'), $Message
    Write-Host $line
    Add-Content -Path $LogFile -Value $line -Encoding utf8
}

function Resolve-InstallDir([string]$Explicit) {
    if ($Explicit) { return (Resolve-Path $Explicit).Path }
    $keys = @(
        'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\*',
        'HKLM:\Software\Microsoft\Windows\CurrentVersion\Uninstall\*',
        'HKLM:\Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\*'
    )
    foreach ($key in $keys) {
        foreach ($item in (Get-ItemProperty $key -ErrorAction SilentlyContinue)) {
            if ($item.DisplayName -match 'Daily Stock Analysis' -and $item.InstallLocation) {
                if (Test-Path (Join-Path $item.InstallLocation $AppExeName)) { return $item.InstallLocation }
            }
        }
    }
    foreach ($candidate in @('D:\dsa\Daily', (Join-Path $env:LOCALAPPDATA 'Programs\Daily Stock Analysis'))) {
        if (Test-Path (Join-Path $candidate $AppExeName)) { return $candidate }
    }
    throw "找不到 DSA 安装目录，请用 -InstallDir 指定。"
}

function Get-InstalledVersion([string]$Dir) {
    $marker = Join-Path $Dir 'resources\VERSION'
    if (Test-Path $marker) { return (Get-Content $marker -Raw).Trim() }
    return $null
}

function Get-SevenZip {
    $local = Join-Path $PSScriptRoot '7za.exe'
    if (Test-Path $local) { return $local }
    $candidate = Join-Path $env:LOCALAPPDATA 'dsa-update\7za.exe'
    if (Test-Path $candidate) { return $candidate }
    $url = "https://github.com/$Repo/releases/latest/download/7za.exe"
    Write-Log "下载 7za.exe ..."
    Invoke-WebRequest -Uri $url -OutFile $candidate -UseBasicParsing -TimeoutSec 120
    return $candidate
}

function Stop-App([string]$Dir) {
    $exe = Join-Path $Dir $AppExeName
    $procs = Get-Process | Where-Object {
        try { $_.Path -eq $exe } catch { $false }
    }
    if (-not $procs) { return }
    Write-Log ("关闭正在运行的应用：{0}" -f (($procs | ForEach-Object Id) -join ','))
    foreach ($proc in $procs) { $null = $proc.CloseMainWindow() }
    Start-Sleep -Seconds 3
    $still = Get-Process | Where-Object { try { $_.Path -eq $exe } catch { $false } }
    foreach ($proc in $still) { Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue }
    Start-Sleep -Seconds 2
}

$installDir = Resolve-InstallDir $InstallDir
Write-Log "安装目录：$installDir"
$installed = Get-InstalledVersion $installDir
if ($installed) { Write-Log "当前版本：$installed" } else { Write-Log "当前版本：未知（首次更新）" }

$release = $null
$latestTag = $null
if ($InstallerPath) {
    $match = [regex]::Match((Split-Path $InstallerPath -Leaf), '-installer-(.+?)\.exe$')
    if (-not $match.Success) { throw "无法从文件名解析版本：$InstallerPath" }
    $latestTag = $match.Groups[1].Value
    Write-Log "离线模式，使用本地安装包（版本 $latestTag）"
} else {
    try {
        $headers = @{ 'User-Agent' = 'dsa-updater'; 'Accept' = 'application/vnd.github+json' }
        $release = Invoke-RestMethod -Uri "https://api.github.com/repos/$Repo/releases/latest" -Headers $headers -TimeoutSec 60
        $latestTag = $release.tag_name
    } catch {
        Write-Log "GitHub API 不可用（可能是匿名限流），改用发布页跳转获取版本。"
        $resp = Invoke-WebRequest -Uri "https://github.com/$Repo/releases/latest" -UseBasicParsing -MaximumRedirection 0 -ErrorAction SilentlyContinue
        $location = $resp.Headers['Location']
        if (-not $location) { throw "无法确定最新版本：$($_.Exception.Message)" }
        $latestTag = ($location -split '/')[-1]
    }
    Write-Log "最新版本：$latestTag"
}

if ($installed -and ($installed -eq $latestTag) -and -not $Force) {
    Write-Log "已是最新，无需更新。"
    exit 0
}

$asset = $release.assets | Where-Object { $_.name -like '*-installer-*.exe' } | Select-Object -First 1
if (-not $asset -and -not $InstallerPath) { throw "该 Release 没有找到安装包资产。" }

if ($CheckOnly) {
    Write-Log ("可更新：{0} -> {1}（{2} MB）" -f $(if ($installed) { $installed } else { '未知' }), $latestTag, [math]::Round($asset.size / 1MB, 1))
    exit 0
}

$sevenZip = Get-SevenZip
$work = Join-Path $LogDir ('payload-' + $latestTag)
if (Test-Path $work) { Remove-Item $work -Recurse -Force }
$null = New-Item -ItemType Directory -Force -Path $work

if ($InstallerPath) {
    $setup = (Resolve-Path $InstallerPath).Path
    $match = [regex]::Match((Split-Path $setup -Leaf), '-installer-(.+?)\.exe$')
    if ($match.Success) { $latestTag = $match.Groups[1].Value }
    Write-Log "使用本地安装包：$setup（版本 $latestTag）"
} else {
    $setup = Join-Path $work $asset.name
    Write-Log ("下载安装包 {0}（{1} MB）..." -f $asset.name, [math]::Round($asset.size / 1MB, 1))
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    Invoke-WebRequest -Uri $asset.browser_download_url -OutFile $setup -UseBasicParsing -TimeoutSec 3600
    $sw.Stop()
    $sizeMb = (Get-Item $setup).Length / 1MB
    Write-Log ("下载完成：{0:N1} MB，{1:N1} 秒，{2:N2} MB/s" -f $sizeMb, $sw.Elapsed.TotalSeconds, ($sizeMb / $sw.Elapsed.TotalSeconds))
}

Write-Log "解包 ..."
$extract = Join-Path $work 'extracted'
& $sevenZip x -y "-o$extract" $setup | Out-Null
if ($LASTEXITCODE -ne 0) { throw "7-Zip 解包失败，退出码 $LASTEXITCODE" }

$newPayload = Join-Path $extract 'resources'
if (-not (Test-Path (Join-Path $newPayload 'app.asar'))) { throw "解包结果里没有 resources\app.asar" }

Stop-App $installDir

$backupRoot = Join-Path $LogDir ('backup-' + (Get-Date -Format 'yyyyMMdd-HHmmss'))
$null = New-Item -ItemType Directory -Force -Path $backupRoot
Write-Log "备份现有程序到 $backupRoot"
Copy-Item (Join-Path $installDir 'resources\app.asar') (Join-Path $backupRoot 'app.asar') -Force
Copy-Item (Join-Path $installDir 'resources\backend') (Join-Path $backupRoot 'backend') -Recurse -Force

Write-Log "替换 app.asar 与 backend ..."
Copy-Item (Join-Path $newPayload 'app.asar') (Join-Path $installDir 'resources\app.asar') -Force
Remove-Item (Join-Path $installDir 'resources\backend') -Recurse -Force -ErrorAction SilentlyContinue
Copy-Item (Join-Path $newPayload 'backend') (Join-Path $installDir 'resources\backend') -Recurse -Force
if (Test-Path (Join-Path $newPayload '.env.example')) {
    Copy-Item (Join-Path $newPayload '.env.example') (Join-Path $installDir 'resources\.env.example') -Force
}
Set-Content -Path (Join-Path $installDir 'resources\VERSION') -Value $latestTag -Encoding ascii

Write-Log ("更新完成：{0}（数据与配置未改动）" -f $latestTag)
if (-not $NoRestart) {
    Write-Log "启动应用 ..."
    Start-Process -FilePath (Join-Path $installDir $AppExeName) -WorkingDirectory $installDir
}
Write-Log "日志：$LogFile"
exit 0


