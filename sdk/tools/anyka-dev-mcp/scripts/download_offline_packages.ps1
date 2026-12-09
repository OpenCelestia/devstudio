<#
.SYNOPSIS
    在一台“有网（或有内网 pip 源）”的机器上，为 anyka-dev-mcp 制作离线安装包。

.DESCRIPTION
    目标机器完全无网时，pip 无法解析依赖。本脚本在有网机器上把
    requirements.txt 的全部依赖 + **两份主 wheel**（anyka-dev-mcp 与 usb_burn_cli）
    下载到同一个目录，拷到目标机后即可用 install_anyka_dev_mcp.ps1 -Offline 安装：

        pip install --no-index --find-links <目录> anyka_dev_mcp-*.whl
        pip install --no-index --find-links <目录> --no-deps usb_burn_cli-*.whl

    重要：wheel 带平台/版本标签（如 cp311-win_amd64），
    下载机的【操作系统 + Python 版本】必须与目标机一致，否则装不上。
    下载完成后会生成 OFFLINE_INFO.txt 记录这一信息，目标机上可直接核对。

.PARAMETER OutDir
    输出目录，默认 <本脚本目录>\offline_packages

.PARAMETER PythonExe
    用于下载的解释器（本人建议 3.10~3.13，与目标机同版本）。
    默认自动挑选 3.10~3.13。

.PARAMETER WithPsutil
    连同推荐 extras 的 psutil 一起下载。

.PARAMETER SkipBurnCli
    不纳入第二份 wheel（usb_burn_cli）。默认**两份都打包**。

.PARAMETER BurnCliWheel
    usb_burn_cli whl 路径。默认自动在 scripts\、上级目录、OutDir 及
    D:\cli_burntool\usb_burn_cli\wheel\dist 中查找 usb_burn_cli-*.whl；
    若这些位置只有发布 zip（usb_burn_cli-*.zip），会自动从 zip 里取出 whl 再用。

.PARAMETER TargetPython
    目标机 Python 版本（如 3.11）。跨版本下载时用，例如本机 3.12 下载给 3.11 用。

.PARAMETER TargetPlatform
    目标机平台标签（如 win_amd64、manylinux2014_x86_64）。
    跨平台下载时用；指定后必须同时给 -TargetPython。

.PARAMETER IndexUrl / TrustedHost
    有网机器可用的 pip 源。默认 29 网段代理源。

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File download_offline_packages.ps1 -WithPsutil

.EXAMPLE
    # 本机 Python 3.12，给目标机 3.11 / Windows x64 下载
    powershell -ExecutionPolicy Bypass -File download_offline_packages.ps1 -TargetPython 3.11 -TargetPlatform win_amd64
#>
[CmdletBinding()]
param(
    [string]$OutDir,
    [string]$PythonExe,
    [switch]$WithPsutil,
    [switch]$SkipBurnCli,
    [string]$BurnCliWheel,
    [string]$RequirementsFile,
    [string]$TargetPython,
    [string]$TargetPlatform,
    [string]$IndexUrl = 'http://172.29.5.180:8681/repository/pypi-proxy2/simple',
    [string]$TrustedHost = '172.29.5.180'
)

$ErrorActionPreference = 'Continue'

# Windows 中文系统默认 GBK：python 输出中文易报 GBK 编码错，pip 读 UTF-8 的 requirements.txt
# 也可能解码失败。强制 UTF-8 模式。
$env:PYTHONIOENCODING = 'utf-8'
$env:PYTHONUTF8 = '1'

$script:Utf8 = New-Object System.Text.UTF8Encoding $false
function Sync-Encoding {
    try {
        if ([Console]::OutputEncoding.WebName -ne 'utf-8') {
            [Console]::OutputEncoding = $script:Utf8
            $script:OutputEncoding = $script:Utf8
        }
    } catch { }
}
Sync-Encoding

function Info($m) { Sync-Encoding; Write-Host "[INFO] $m" -ForegroundColor Cyan }
function Ok($m)   { Sync-Encoding; Write-Host "[ OK ] $m" -ForegroundColor Green }
function Warn($m) { Sync-Encoding; Write-Host "[WARN] $m" -ForegroundColor Yellow }
function Fail($m) { Sync-Encoding; Write-Host "[FAIL] $m" -ForegroundColor Red; exit 1 }

$PyProbe = "import sys;print('{0}.{1}.{2}'.format(sys.version_info[0],sys.version_info[1],sys.version_info[2]))"

function Get-PyVersion([string]$exe) {
    try {
        $out = & $exe -c $PyProbe 2>$null
        if ($LASTEXITCODE -ne 0 -or -not $out) { return $null }
        return [version]($out.Trim())
    } catch { return $null }
}
function Test-PyRange($v) { return ($v -and ($v -ge [version]'3.10') -and ($v -lt [version]'3.14')) }

$here = Split-Path -Parent $PSCommandPath
if (-not $OutDir) { $OutDir = Join-Path $here 'offline_packages' }
if (-not $RequirementsFile) {
    $RequirementsFile = Join-Path $here 'requirements.txt'
}
if (-not (Test-Path $RequirementsFile)) { Fail "找不到依赖清单: $RequirementsFile" }

New-Item -ItemType Directory -Force -Path $OutDir | Out-Null

# --------------------------------------------------------------------------
# 1. 选解释器
# --------------------------------------------------------------------------
$candidates = @()
if ($PythonExe) { $candidates += $PythonExe }
$verMap = @{ '3.13' = '313'; '3.12' = '312'; '3.11' = '311'; '3.10' = '310' }
foreach ($v in @('3.12', '3.13', '3.11', '3.10')) {
    $p = Join-Path $env:LOCALAPPDATA ('Programs\Python\Python' + $verMap[$v] + '\python.exe')
    if (Test-Path $p) { $candidates += $p }
}
$pyLauncher = (Get-Command py -ErrorAction SilentlyContinue).Source
if ($pyLauncher) {
    foreach ($v in @('3.13', '3.12', '3.11', '3.10')) {
        $out = & $pyLauncher "-$v" -c 'import sys;print(sys.executable)' 2>$null
        if ($LASTEXITCODE -eq 0 -and $out) { $candidates += $out.Trim() }
    }
}
foreach ($cmdName in @('python', 'python3')) {
    $c = Get-Command $cmdName -ErrorAction SilentlyContinue
    if ($c) { $candidates += $c.Source }
}

$chosen = $null; $chosenVer = $null; $seen = @(); $found = @()
foreach ($c in $candidates) {
    if (-not $c) { continue }
    $key = $c.ToLower()
    if ($seen -contains $key) { continue }
    $seen += $key
    if (-not (Test-Path $c)) { continue }
    $v = Get-PyVersion $c
    if (-not $v) { continue }
    $found += [pscustomobject]@{ Exe = $c; Ver = $v }
    if (-not $chosen -and (Test-PyRange $v)) { $chosen = $c; $chosenVer = $v }
}
if (-not $chosen) {
    if ($found.Count -gt 0) {
        Sync-Encoding
        Write-Host '本机检测到的 Python：' -ForegroundColor Yellow
        foreach ($f in $found) { Write-Host "    Python $($f.Ver)  ->  $($f.Exe)" -ForegroundColor Yellow }
        Fail '以上版本都不在 3.10~3.13（本包要求 >=3.10,<3.14）。请安装 Python 3.11/3.12 后再下载，或用 -PythonExe 指定。'
    }
    Fail '本机未找到 3.10~3.13 的 Python，请先安装（或用 -PythonExe 指定）。'
}
Ok "下载用解释器: $chosen (Python $chosenVer)"

# 目标 Python 版本（决定 wheel 标签）
if (-not $TargetPython) { $TargetPython = ('{0}.{1}' -f $chosenVer.Major, $chosenVer.Minor) }
$tpParts = $TargetPython.Split('.')
if ($tpParts.Count -lt 2) { Fail '-TargetPython 需形如 3.11' }
$tpVer = [version]('{0}.{1}' -f $tpParts[0], $tpParts[1])
if (-not (Test-PyRange $tpVer)) { Fail "目标 Python $TargetPython 不在 3.10~3.13，本包装不上。" }
if (-not $TargetPlatform -and ($tpVer.Major -ne $chosenVer.Major -or $tpVer.Minor -ne $chosenVer.Minor)) {
    Fail ("本机 Python $chosenVer 与目标 $TargetPython 不一致，跨版本下载必须同时给 -TargetPlatform（如 win_amd64）。")
}
Info "目标环境: Python $TargetPython$(if ($TargetPlatform) { ' / ' + $TargetPlatform })"

# --------------------------------------------------------------------------
# 2. 下载依赖
# --------------------------------------------------------------------------
$dlArgs = @('-m', 'pip', 'download', '-r', $RequirementsFile, '-d', $OutDir,
            '--index-url', $IndexUrl, '--trusted-host', $TrustedHost,
            '--prefer-binary', '--disable-pip-version-check')
if ($TargetPlatform) {
    $dlArgs += @('--platform', $TargetPlatform, '--python-version', $TargetPython, '--only-binary=:all:')
}

Info ('pip ' + ($dlArgs -join ' '))
& $chosen @dlArgs
if ($LASTEXITCODE -ne 0) { Fail '依赖下载失败。检查 pip 源是否可达，或换 -IndexUrl。' }

if ($WithPsutil) {
    Info '补充下载 psutil（推荐 extras）'
    $pArgs = @('-m', 'pip', 'download', 'psutil>=5.9', '-d', $OutDir,
               '--index-url', $IndexUrl, '--trusted-host', $TrustedHost,
               '--prefer-binary', '--disable-pip-version-check')
    if ($TargetPlatform) { $pArgs += @('--platform', $TargetPlatform, '--python-version', $TargetPython, '--only-binary=:all:') }
    & $chosen @pArgs | Out-Null
    if ($LASTEXITCODE -ne 0) { Warn 'psutil 下载失败，离线安装时将没有 psutil（不影响主功能）。' }
}

# Windows UART(YMODEM) 升级：ymodem 是运行时依赖；setuptools/wheel 用于离线构建
# 本 skill 自带的 sb/rb 本地包（install_anyka_dev_mcp.ps1 的 5c 步）。
Info '补充下载 Windows YMODEM 工具依赖（ymodem / setuptools / wheel）'
$yArgs = @('-m', 'pip', 'download', 'ymodem', 'setuptools>=61', 'wheel', '-d', $OutDir,
           '--index-url', $IndexUrl, '--trusted-host', $TrustedHost,
           '--prefer-binary', '--disable-pip-version-check')
if ($TargetPlatform) { $yArgs += @('--platform', $TargetPlatform, '--python-version', $TargetPython, '--only-binary=:all:') }
& $chosen @yArgs | Out-Null
if ($LASTEXITCODE -ne 0) { Warn 'ymodem/setuptools/wheel 下载失败，离线安装时 UART(YMODEM) 升级将不可用。' }
Ok '依赖已下载'

# --------------------------------------------------------------------------
# 3. 主 whl 与配套文件一起放进离线目录
# --------------------------------------------------------------------------
$whl = Get-ChildItem $here -Filter 'anyka_dev_mcp-*.whl' -File -ErrorAction SilentlyContinue |
       Sort-Object LastWriteTime -Descending | Select-Object -First 1
if (-not $whl) {
    $zip = Get-ChildItem $here -Filter 'anyka-dev-mcp-*.zip' -File -ErrorAction SilentlyContinue |
           Sort-Object LastWriteTime -Descending | Select-Object -First 1
    if (-not $zip) {
        $zip = Get-ChildItem (Split-Path -Parent $here) -Filter 'anyka-dev-mcp-*.zip' -File -ErrorAction SilentlyContinue |
               Sort-Object LastWriteTime -Descending | Select-Object -First 1
    }
    if (-not $zip) { Fail '找不到主 whl 或其发布 zip，请把发布包放到 skill 的 scripts 目录，或用 -RequirementsFile 同目录放置。' }
    Info "从 $($zip.Name) 提取主 whl"
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $z = [System.IO.Compression.ZipFile]::OpenRead($zip.FullName)
    try {
        foreach ($e in $z.Entries) {
            if ($e.Name -like 'anyka_dev_mcp-*.whl') {
                [System.IO.Compression.ZipFileExtensions]::ExtractToFile($e, (Join-Path $OutDir $e.Name), $true)
            }
        }
    } finally { $z.Dispose() }
    $whl = Get-ChildItem $OutDir -Filter 'anyka_dev_mcp-*.whl' -File | Sort-Object LastWriteTime -Descending | Select-Object -First 1
}
if (-not $whl) { Fail '未能取得主 whl。' }
if ($whl.Directory.FullName -ne (Resolve-Path $OutDir).Path) {
    Copy-Item $whl.FullName $OutDir -Force
}
Copy-Item $RequirementsFile $OutDir -Force
Ok "主 whl 已放入: $(Split-Path -Leaf $whl.FullName)"

# --------------------------------------------------------------------------
# 3b. 第二份 wheel：usb_burn_cli（无外部依赖，直接拷贝即可）
# --------------------------------------------------------------------------
$ubcWhl = $null
if (-not $SkipBurnCli) {
    $ubcCands = @()
    if ($BurnCliWheel) { $ubcCands += $BurnCliWheel }
    $ubcCands += @($here, (Split-Path -Parent $here), $OutDir, 'D:\cli_burntool\usb_burn_cli\wheel\dist')
    foreach ($c in $ubcCands) {
        if (-not $c) { continue }
        if (Test-Path $c -PathType Leaf) { $ubcWhl = Get-Item $c; break }
        if (-not (Test-Path $c -PathType Container)) { continue }
        $hit = Get-ChildItem $c -Filter 'usb_burn_cli-*.whl' -File -ErrorAction SilentlyContinue |
               Sort-Object LastWriteTime -Descending | Select-Object -First 1
        if ($hit) { $ubcWhl = $hit; break }
    }
    if (-not $ubcWhl) {
        # 没有独立 whl 时，从发布 zip（usb_burn_cli-*.zip）里取出 whl 再用
        $ubcZip = $null
        foreach ($c in $ubcCands) {
            if (-not $c) { continue }
            if ($c -like '*.zip' -and (Test-Path $c -PathType Leaf)) { $ubcZip = Get-Item $c; break }
            if (-not (Test-Path $c -PathType Container)) { continue }
            $zhit = Get-ChildItem $c -Filter 'usb_burn_cli-*.zip' -File -ErrorAction SilentlyContinue |
                    Sort-Object LastWriteTime -Descending | Select-Object -First 1
            if ($zhit) { $ubcZip = $zhit; break }
        }
        if ($ubcZip) {
            try {
                $z2 = [System.IO.Compression.ZipFile]::OpenRead($ubcZip.FullName)
                try {
                    $we = $z2.Entries | Where-Object { $_.Name -like 'usb_burn_cli-*.whl' } |
                          Sort-Object Name -Descending | Select-Object -First 1
                    if ($we) {
                        $dest = Join-Path $OutDir $we.Name
                        [System.IO.Compression.ZipFileExtensions]::ExtractToFile($we, $dest, $true)
                        $ubcWhl = Get-Item $dest
                        Info "从发布 zip 取出烧录 CLI wheel: $($ubcZip.Name) -> $($we.Name)"
                    }
                } finally { $z2.Dispose() }
            } catch { Warn "从 $($ubcZip.Name) 取 whl 失败: $($_.Exception.Message)" }
        }
    }
    if ($ubcWhl) {
        if ($ubcWhl.Directory.FullName -ne (Resolve-Path $OutDir).Path) { Copy-Item $ubcWhl.FullName $OutDir -Force }
        Ok "usb_burn_cli whl 已放入: $($ubcWhl.Name)"
    } else {
        Warn '未找到 usb_burn_cli（*.whl 或 *.zip），离线包中将没有烧录 CLI（目标机装完后需自行准备 --cli-path）。'
        Warn '  用 -BurnCliWheel <路径> 指定，或把 usb_burn_cli-*.zip / *.whl 放到 scripts\ 目录。'
    }
}

# --------------------------------------------------------------------------
# 4. 生成信息文件（目标机上核对用）
# --------------------------------------------------------------------------
$files = Get-ChildItem $OutDir -File | Sort-Object Name
$totalMb = [math]::Round((($files | Measure-Object Length -Sum).Sum / 1MB), 1)
$infoPath = Join-Path $OutDir 'OFFLINE_INFO.txt'
$lines = @(
    'Anyka 烧录/串口升级 MCP 离线安装包（两份 wheel）',
    '=========================================',
    "生成时间      : $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')",
    "下载机        : $env:COMPUTERNAME  ($([System.Environment]::OSVersion.VersionString))",
    "下载用 Python : $chosenVer  ($chosen)",
    "目标 Python   : $TargetPython   <-- 目标机必须一致，否则 wheel 标签不匹配",
    "目标平台      : $(if ($TargetPlatform) { $TargetPlatform } else { '与下载机相同（本机默认）' })",
    "pip 源        : $IndexUrl",
    "文件数        : $($files.Count)",
    "总大小        : $totalMb MB",
    '',
    '本包包含两份 wheel（目标机上装进同一个 venv）：',
    '  1) anyka_dev_mcp-*.whl   MCP 服务 + 启动器',
    '  2) usb_burn_cli-*.whl    烧录 CLI（无外部依赖，内置三平台二进制）',
    '',
    '目标机（无网）安装：',
    '  powershell -ExecutionPolicy Bypass -File install_anyka_dev_mcp.ps1 -Offline -OfflineDir <本目录>',
    '或手工（两份都要装，同一个 venv）：',
    ('  <venv>\Scripts\python.exe -m pip install --no-index --find-links <本目录> ' + (Split-Path -Leaf $whl.FullName)),
    ('  <venv>\Scripts\python.exe -m pip install --no-index --find-links <本目录> --no-deps ' + $(if ($ubcWhl) { Split-Path -Leaf $ubcWhl.FullName } else { 'usb_burn_cli-*.whl' })),
    '',
    '文件清单：'
)
foreach ($f in $files) { if ($f.Name -ne 'OFFLINE_INFO.txt') { $lines += ('  ' + $f.Name) } }
[System.IO.File]::WriteAllLines($infoPath, $lines, (New-Object System.Text.UTF8Encoding($false)))

Sync-Encoding
Write-Host ''
Ok "离线包已就绪: $OutDir  （$($files.Count) 个文件 / $totalMb MB）"
Write-Host '下一步：整个目录拷到目标机（U 盘/共享盘），然后执行：' -ForegroundColor Cyan
Write-Host "    powershell -ExecutionPolicy Bypass -File install_anyka_dev_mcp.ps1 -Offline -OfflineDir `"$OutDir`"" -ForegroundColor Cyan
exit 0
