<#
.SYNOPSIS
    安装 Anyka 烧录/串口升级 MCP 工具包——**两份 wheel 都装进同一个 venv**：
      1. anyka-dev-mcp （MCP 服务：scsi-upgrade-mcp / uart-log-debug-mcp + 启动器）
      2. usb_burn_cli  （烧录 CLI，内置 Windows/Linux/RPi 三平台二进制）
    版本号不写死：一律从 -PackageDir / 本脚本目录下的实际包读，与已装版本比对后
    决定装或跳过（不一致或没装过 → 装；一致 → 跳过）。

.DESCRIPTION
    执行动作：
      1. 定位发布包（zip 或 whl）并解压到临时目录
      2. 用 SHA256SUMS 校验 whl / VERSION.txt
      3. 校验 Python 版本落在 3.10 ~ 3.13（主包要求 >=3.10,<3.14）
      4. 创建（或复用）venv
      5. **版本比对：已装版本 == wheel 版本 → 跳过，不一致或未装 → 安装**（两份包各自判断；-Force 强制重装）
      6. 安装后 import 自检 + 两份 --version + 输出 usb_burn_cli 二进制路径（即 --cli-path 应填值）
    不修改已有 ~/.anyka-mcp/config.json。

    为何两份都要装在 venv 里：scsi-upgrade-mcp 调 usb_burn_cli 做实际烧录，
    两者必须版本匹配；装在其他解释器/系统环境会导致 MCP 找不到 CLI 或版本错配。

.PARAMETER PackageDir
    zip 或 whl 所在目录。默认自动查找本脚本上级目录的 scripts\ 与上级目录。

.PARAMETER VenvDir
    venv 目录。默认 %USERPROFILE%\.anyka-dev-mcp-venv。

.PARAMETER Force
    强制重装/换包：即使已装版本与 wheel 一致也重装（pip install --force-reinstall）。
    **默认不需要 -Force**：脚本会自动比对版本——未安装 → 装；版本不一致 → 装；
    版本一致 → 跳过（仅做 import 自检确认环境没坏）。

.PARAMETER WithPsutil
    额外安装 psutil（提升 anyka-dev-mcp stop/status 进程校验精度，官方推荐）。

.PARAMETER SkipBurnCli
    跳过第二份 wheel（usb_burn_cli）。默认**装两份**；只有用户明确只要 MCP 服务时用。

.PARAMETER SkipYmodem
    跳过 Windows 端 YMODEM 工具（pip 包 ymodem + 本 skill 的 sb/rb 入口）。
    默认安装：U-Boot UART 升级（uboot_upgrade_uart / loady）需要宿主端 `sb`。

.PARAMETER BurnCliWheel
    usb_burn_cli whl 路径。默认自动在 -PackageDir、本脚本目录、
    D:\cli_burntool\usb_burn_cli\wheel\dist 中查找 usb_burn_cli-*.whl；
    若这些位置只有发布 zip（usb_burn_cli-*.zip），会自动从 zip 里取出 whl 再用。

.PARAMETER UseRequirements
    先按 scripts\requirements.txt 预装依赖，再用 --no-deps 装主 whl。
    适用于内网源无法自动解析依赖、或需要严格按清单装包的场景。

.PARAMETER Offline
    【无网安装】目标机完全无法访问 pip 源时使用：
    全部依赖从 -OfflineDir 本地目录解析（pip --no-index --find-links），
    不再升级 pip、不再联网。需先用 download_offline_packages.ps1 在有网机器上备好离线包。

.PARAMETER OfflineDir
    离线包目录（含 anyka_dev_mcp-*.whl 与全部依赖 wheel）。
    默认按顺序查找：<skill>\scripts\offline_packages、<skill>\offline_packages、
    <skill>\scripts（即主 whl 与依赖放同一目录的情形）。

.PARAMETER IndexUrl / TrustedHost
    内网 pip 源。默认 29 网段代理源。

.PARAMETER PythonExe
    指定用于建 venv 的解释器（需 3.10~3.13）。默认自动挑选。

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File install_anyka_dev_mcp.ps1 -WithPsutil

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File install_anyka_dev_mcp.ps1 -Force -PackageDir D:\pkg
#>
[CmdletBinding()]
param(
    [string]$PackageDir,
    [string]$VenvDir = (Join-Path $env:USERPROFILE '.anyka-dev-mcp-venv'),
    [switch]$Force,
    [switch]$WithPsutil,
    [switch]$UseRequirements,
    [switch]$SkipBurnCli,
    [switch]$SkipYmodem,
    [string]$BurnCliWheel,
    [switch]$Offline,
    [string]$OfflineDir,
    [string]$RequirementsFile,
    [string]$IndexUrl = 'http://172.29.5.180:8681/repository/pypi-proxy2/simple',
    [string]$TrustedHost = '172.29.5.180',
    [string]$PythonExe
)

$ErrorActionPreference = 'Continue'

# Windows 中文系统默认 GBK：python 输出中文会报 GBK 编码错，且 pip 读 UTF-8 文件（requirements.txt）
# 可能解码失败。强制 UTF-8 模式（等同 PYTHONIOENCODING=utf-8 / PYTHONUTF8=1）。
$env:PYTHONIOENCODING = 'utf-8'
$env:PYTHONUTF8 = '1'

# 统一控制台编码为 UTF-8；pip / python 跑完后某些环境会把 OutputEncoding 改回去，
# 导致后续中文变乱码，所以每次输出前都重新对齐一次。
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
function Say($m)  { Sync-Encoding; Write-Host $m }
function Fail($m) { Sync-Encoding; Write-Host "[FAIL] $m" -ForegroundColor Red; exit 1 }

# 注意：传给原生 python 的 -c 代码里不能出现双引号，PowerShell 5.1 会吞掉，
# python 收到残缺语句后直接退出非 0（之前就因此误判“没有可用 Python”）。只用单引号。
$PyProbe = "import sys;print('{0}.{1}.{2}'.format(sys.version_info[0],sys.version_info[1],sys.version_info[2]))"

function Get-PyVersion([string]$exe) {
    try {
        $out = & $exe -c $PyProbe 2>$null
        if ($LASTEXITCODE -ne 0 -or -not $out) { return $null }
        return [version]($out.Trim())
    } catch { return $null }
}

function Test-PyRange($v) {
    return ($v -and ($v -ge [version]'3.10') -and ($v -lt [version]'3.14'))
}

# 查 venv 里已安装的包版本（可能多个：异常的多个 dist-info 共存）。
# 返回：$null（未安装）/ 字符串（版本）/ 逗号分隔（多版本共存）
# 注意：-c 代码只用单引号（PS 5.1 会吞双引号）。
$VerProbe = "import sys;from importlib.metadata import distributions as D;n='__PKG__';vs=sorted({str(d.version) for d in D() if (d.metadata['Name'] or '').lower().replace('_','-')==n.lower().replace('_','-')});print(','.join(vs))"
function Get-InstalledVersion([string]$py, [string]$name) {
    $code = $VerProbe.Replace('__PKG__', $name)
    try {
        $out = & $py -c $code 2>$null
        if ($LASTEXITCODE -ne 0) { return $null }
        $s = ([string]$out).Trim()
        if (-not $s) { return $null }
        return $s
    } catch { return $null }
}

# --------------------------------------------------------------------------
# 1. 定位 whl / zip
# --------------------------------------------------------------------------
if (-not $PackageDir) {
    $here = Split-Path -Parent $PSCommandPath
    $cands = @((Join-Path $here 'scripts'), (Split-Path -Parent $here), $here)
    # 离线模式下优先看离线包目录（既有主 whl，又有全部依赖 wheel）
    if ($Offline) {
        if ($OfflineDir) { $cands = @($OfflineDir) + $cands }
        else {
            $cands = @(
                (Join-Path $here 'offline_packages'),
                (Join-Path (Split-Path -Parent $here) 'offline_packages'),
                (Join-Path (Split-Path -Parent $here) 'scripts\offline_packages')
            ) + $cands
        }
    }
    foreach ($cand in $cands) {
        if (-not (Test-Path $cand)) { continue }
        $hit = Get-ChildItem $cand -File -ErrorAction SilentlyContinue |
               Where-Object { $_.Name -like 'anyka_dev_mcp-*.whl' -or $_.Name -like 'anyka-dev-mcp-*.zip' }
        if ($hit) { $PackageDir = $cand; break }
    }
}
if (-not $PackageDir -or -not (Test-Path $PackageDir)) {
    Fail '找不到发布包目录，请用 -PackageDir 指定 zip / whl 所在目录。'
}

$workDir = (Resolve-Path $PackageDir).Path
$whl = Get-ChildItem $workDir -Filter 'anyka_dev_mcp-*.whl' -File -ErrorAction SilentlyContinue |
       Sort-Object LastWriteTime -Descending | Select-Object -First 1
$zip = Get-ChildItem $workDir -Filter 'anyka-dev-mcp-*.zip' -File -ErrorAction SilentlyContinue |
       Sort-Object LastWriteTime -Descending | Select-Object -First 1

$extractDir = $null
if (-not $whl) {
    if (-not $zip) { Fail "目录 $workDir 下既没有 anyka_dev_mcp-*.whl 也没有 anyka-dev-mcp-*.zip。" }
    $extractDir = Join-Path ([System.IO.Path]::GetTempPath()) ('anyka-dev-mcp-install-' + [guid]::NewGuid().ToString('N').Substring(0, 8))
    Info "解压 $($zip.Name) -> $extractDir"
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [System.IO.Compression.ZipFile]::ExtractToDirectory($zip.FullName, $extractDir)
    $whl = Get-ChildItem $extractDir -Filter 'anyka_dev_mcp-*.whl' -File -Recurse -ErrorAction SilentlyContinue |
           Sort-Object LastWriteTime -Descending | Select-Object -First 1
    if (-not $whl) { Fail 'zip 内没有 anyka_dev_mcp-*.whl，请确认拿到的是发布包而不是源码包。' }
}
Info "wheel: $($whl.FullName)"

# 从 wheel 文件名推导版本号（如 anyka_dev_mcp-1.0.4-py3-none-any.whl -> 1.0.4），
# 用于后续与 pip show 实际版本比对，防止装成别的包/旧包。
$expectedVer = $null
if ($whl.Name -match '^anyka_dev_mcp-([0-9][^-]*)-') { $expectedVer = $Matches[1] }
if ($expectedVer) { Info "wheel 版本号: $expectedVer" } else { Warn '无法从 wheel 文件名解析版本号，跳过版本比对。' }

# --------------------------------------------------------------------------
# 2. SHA256SUMS 校验
# --------------------------------------------------------------------------
$sumsFile = Get-ChildItem $whl.Directory.FullName -Filter 'SHA256SUMS' -File -ErrorAction SilentlyContinue | Select-Object -First 1
if ($sumsFile) {
    $bad = @(); $checked = 0
    foreach ($line in Get-Content $sumsFile.FullName -Encoding UTF8) {
        if ($line -notmatch '^\s*([0-9a-fA-F]{64})\s+\*?(.+?)\s*$') { continue }
        $expect = $Matches[1].ToLower()
        $name = ($Matches[2] -replace '^\./', '')
        $target = Join-Path $whl.Directory.FullName $name
        if (-not (Test-Path $target)) { Warn "SHA256SUMS 列出的 $name 不存在，跳过"; continue }
        $actual = (Get-FileHash $target -Algorithm SHA256).Hash.ToLower()
        $checked++
        if ($actual -ne $expect) { $bad += $name } else { Ok "sha256 通过: $name" }
    }
    if ($bad.Count -gt 0) { Fail ('文件校验失败（可能损坏或被篡改）: ' + ($bad -join ', ')) }
    if ($checked -eq 0) { Warn 'SHA256SUMS 内容无法解析，跳过校验。' }
} else {
    Warn '未找到 SHA256SUMS，跳过完整性校验。'
}

# 离线包目录：主 whl 与依赖 wheel 都在这里
$offlineSource = $null
if ($Offline) {
    $hereDir = Split-Path -Parent $PSCommandPath
    $offCands = @()
    if ($OfflineDir) { $offCands += $OfflineDir }
    $offCands += @(
        $workDir,
        (Join-Path $hereDir 'offline_packages'),
        (Join-Path (Split-Path -Parent $hereDir) 'offline_packages'),
        (Join-Path (Split-Path -Parent $hereDir) 'scripts\offline_packages')
    )
    foreach ($o in $offCands) {
        if (-not $o -or -not (Test-Path $o)) { continue }
        # 判定为离线目录：除主 whl 外，至少还有依赖 wheel
        $allWhl = Get-ChildItem $o -Filter '*.whl' -File -ErrorAction SilentlyContinue
        if (($allWhl | Where-Object { $_.Name -notlike 'anyka_dev_mcp-*' }).Count -gt 0) { $offlineSource = (Resolve-Path $o).Path; break }
        if ($OfflineDir -and ((Resolve-Path $o).Path -eq (Resolve-Path $OfflineDir -ErrorAction SilentlyContinue).Path)) {
            Fail "离线目录 $o 里只有主 whl，没有依赖 wheel。请先在 <有网的机器> 上执行 download_offline_packages.ps1 生完整离线包。"
        }
    }
    if (-not $offlineSource) {
        Fail '离线模式（-Offline）：未找到含依赖 wheel 的离线目录。请在有网机器执行 scripts\download_offline_packages.ps1，再把生成的 offline_packages 整个拷到本机，并用 -OfflineDir 指定。'
    }
    Info "离线依赖目录: $offlineSource"
    $offlineInfo = Join-Path $offlineSource 'OFFLINE_INFO.txt'
    if (Test-Path $offlineInfo) {
        $infoLine = Select-String -Path $offlineInfo -Pattern '^目标 Python' | Select-Object -First 1
        if ($infoLine) { Ok ('离线包信息: ' + $infoLine.Line.Trim()) } else { Warn 'OFFLINE_INFO.txt 中无目标 Python 记录。' }
    }
}

# --------------------------------------------------------------------------
# 3. 挑选 3.10 ~ 3.13 解释器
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
    if ($chosen) { continue }
    if (Test-PyRange $v) { $chosen = $c; $chosenVer = $v }
    else { Warn "跳过 $c（Python $v 不在 3.10~3.13）" }
}

if (-not $chosen) {
    # 版本不对时必须把“检测到什么”与“该怎么办”都讲清楚，不让用户去猜。
    Write-Host ''
    if ($found.Count -gt 0) {
        Write-Host '本机检测到的 Python：' -ForegroundColor Yellow
        foreach ($f in $found) { Write-Host "    Python $($f.Ver)  ->  $($f.Exe)" -ForegroundColor Yellow }
        $seenVer = ($found | ForEach-Object { $_.Ver }) -join ', '
        Fail ('以上版本（' + $seenVer + '）均在支持范围之外。主包 anyka_dev_mcp 要求 Python 3.10~3.13' + '（requires-python = >=3.10,<3.14，3.14+ 装不上），本 skill 已验证的是 3.11.9。' + '请安装 Python 3.12（推荐）或 3.11，再用 -PythonExe <路径> 重新执行。')
    } else {
        Fail '本机未找到任何可用的 Python。请安装 Python 3.12（推荐）或 3.11（3.10~3.13 均可，3.14+ 不支持），再用 -PythonExe <路径> 指定。'
    }
}
Ok "解释器: $chosen (Python $chosenVer) —— 本包要求 3.10~3.13，本 skill 实测版本为 3.11.9"

# --------------------------------------------------------------------------
# 4. venv
# --------------------------------------------------------------------------
$venvPy = Join-Path $VenvDir 'Scripts\python.exe'
if (Test-Path $venvPy) {
    $vv = Get-PyVersion $venvPy
    if (Test-PyRange $vv) {
        Info "复用已有 venv: $VenvDir (Python $vv)"
        $chosenVer = $vv
    } else {
        Fail "已有 venv $VenvDir 的 Python 是 $vv，不在 3.10~3.13（本包要求 >=3.10,<3.14）。可删除该目录重新创建：rmdir /s /q `"$VenvDir`"，或用 -VenvDir 指定其他目录。"
    }
} else {
    Info "创建 venv: $VenvDir"
    & $chosen -m venv $VenvDir
    if (-not (Test-Path $venvPy)) { Fail 'venv 创建失败。' }
    Ok "venv 已创建 (Python $chosenVer)"
}

# --------------------------------------------------------------------------
# 5. 版本比对：已装版本 == 待装 whl 版本 → 跳过；不一致或未装 → 安装
# --------------------------------------------------------------------------
$installedMain = Get-InstalledVersion $venvPy 'anyka-dev-mcp'
$needMain = $false
if ($Force) {
    $needMain = $true
    Info "指定 -Force：强制重装 ①（已装 $installedMain）"
} elseif (-not $installedMain) {
    $needMain = $true
    Info "① anyka-dev-mcp：未安装 → 安装 $expectedVer"
} elseif ($installedMain -and $installedMain.Contains(',')) {
    $needMain = $true
    Warn "① anyka-dev-mcp：检测到多版本共存（$installedMain）→ 重装修复"
} elseif ($expectedVer -and $installedMain -ne $expectedVer) {
    $needMain = $true
    Info "① anyka-dev-mcp：版本不一致（已装 $installedMain，待装 $expectedVer）→ 安装"
} else {
    Info "① anyka-dev-mcp：版本一致（已装 $installedMain = wheel $expectedVer）→ 跳过安装"
}

# 多版本共存时必须 --force-reinstall 才能清掉旧 dist-info
$forceMain = $Force -or ($installedMain -and $installedMain.Contains(','))

if (-not $needMain) {
    # 版本一致不代表环境没坏（依赖可能被删/损坏），import 不通就回退到重装
    & $venvPy -c "import anyka_mcp_launcher, uart_log_debug_mcp, importlib.util as u; __import__('uboot_upgrade_fw_mcp' if u.find_spec('uboot_upgrade_fw_mcp') else 'scsi_upgrade_mcp')" 2>$null
    if ($LASTEXITCODE -ne 0) {
        Warn '① 已装同版本但模块 import 失败，改为重装。'
        $forceMain = $true   # 同版本修复必须 --force-reinstall，否则 pip 认为已装而不补文件
        $needMain = $true
    }
}

# --------------------------------------------------------------------------
# 5a. pip 安装 ①
# --------------------------------------------------------------------------
$spec = if ($WithPsutil) { "$($whl.FullName)[psutil]" } else { $whl.FullName }
$reqUsed = $false

if (-not $needMain) {
    Ok '跳过 ① 安装（已是最新版本，环境可用）'
} elseif ($Offline) {
    # 无网：不升级 pip、不连源，全部从本地目录装
    $pipArgs = @('install', $spec, '--no-index', '--find-links', $offlineSource, '--disable-pip-version-check')
    if ($forceMain) { $pipArgs += '--force-reinstall' }
    Info '离线模式：跳过 pip 升级，使用 --no-index --find-links'
    Info ('pip ' + ($pipArgs -join ' '))
    & $venvPy -m pip @pipArgs
    if ($LASTEXITCODE -ne 0) {
        Fail '离线安装失败。常见原因：离线包与本机 Python 版本不匹配（wheel 标签如 cp311-win_amd64 不符）、或离线目录缺依赖 wheel。详见 offline_packages\OFFLINE_INFO.txt。'
    }
    Ok 'pip 离线安装完成'
} else {
    $pipArgs = @('install', $spec, '--index-url', $IndexUrl, '--trusted-host', $TrustedHost)
    if ($forceMain) { $pipArgs += '--force-reinstall' }
    if ($UseRequirements) { $pipArgs += '--no-deps' }

    & $venvPy -m pip install --upgrade pip --index-url $IndexUrl --trusted-host $TrustedHost --disable-pip-version-check -q 2>$null

    if ($UseRequirements) {
        # 依赖清单优先：requirements.txt 与本 whl 的 METADATA 同口径
        if (-not $RequirementsFile) {
            $reqCandidates = @(
                (Join-Path (Split-Path -Parent $PSCommandPath) 'requirements.txt'),
                (Join-Path $workDir 'requirements.txt')
            )
            $RequirementsFile = $reqCandidates | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1
        }
        if (-not $RequirementsFile -or -not (Test-Path $RequirementsFile)) {
            Fail '指定了 -UseRequirements 但找不到 requirements.txt，请用 -RequirementsFile 给出路径。'
        }
        Info "预装依赖（清单）: $RequirementsFile"
        & $venvPy -m pip install -r $RequirementsFile --index-url $IndexUrl --trusted-host $TrustedHost
        if ($LASTEXITCODE -ne 0) { Fail '依赖预装失败。检查内网源可达性与 requirements.txt 内容。' }
        Ok '依赖预装完成'
        $reqUsed = $true
    }

    Info ('pip ' + ($pipArgs -join ' '))
    & $venvPy -m pip @pipArgs
    if ($LASTEXITCODE -ne 0) {
        Fail 'pip 安装失败。常见原因：Python 版本不符（包要求 3.10~3.13）、内网源不可达（可试 -IndexUrl http://172.29.5.180:8681/repository/pypi-hosted/simple）、源内无 mcp>=2.0。若本机无网，请改用 -Offline。'
    }
    Ok 'pip 安装完成'
}

# --------------------------------------------------------------------------
# 5b. 第二份 wheel：usb_burn_cli（必须在同一个 venv 里）
# --------------------------------------------------------------------------
$burnCliVer = $null
$burnCliBin = $null
$needBurn = $null

if ($SkipBurnCli) {
    Warn '已指定 -SkipBurnCli：不安装 usb_burn_cli。注意 scsi-upgrade-mcp 烧录时需要它，需自行准备 --cli-path。'
} else {
    # 定位 usb_burn_cli-*.whl：参数 > 离线目录 > 主包目录/脚本目录 > 源码仓库 dist
    $ubcWhl = $null
    $ubcCands = @()
    if ($BurnCliWheel) { $ubcCands += $BurnCliWheel }
    if ($Offline -and $offlineSource) { $ubcCands += $offlineSource }
    $ubcCands += @($workDir, (Split-Path -Parent $PSCommandPath), 'D:\cli_burntool\usb_burn_cli\wheel\dist')
    foreach ($c in $ubcCands) {
        if (-not $c) { continue }
        if (Test-Path $c -PathType Leaf) { $ubcWhl = Get-Item $c; break }
        if (-not (Test-Path $c -PathType Container)) { continue }
        $hit = Get-ChildItem $c -Filter 'usb_burn_cli-*.whl' -File -ErrorAction SilentlyContinue |
               Sort-Object LastWriteTime -Descending | Select-Object -First 1
        if ($hit) { $ubcWhl = $hit; break }
    }

    # 没有独立 whl 时，从发布 zip（usb_burn_cli-*.zip）里取出 whl 再用
    if (-not $ubcWhl) {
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
            $ubcStage = Join-Path ([System.IO.Path]::GetTempPath()) ("ubc-whl-" + [guid]::NewGuid().ToString('N').Substring(0,8))
            New-Item -ItemType Directory -Path $ubcStage -Force | Out-Null
            try {
                $z2 = [System.IO.Compression.ZipFile]::OpenRead($ubcZip.FullName)
                try {
                    $we = $z2.Entries | Where-Object { $_.Name -like 'usb_burn_cli-*.whl' } |
                          Sort-Object Name -Descending | Select-Object -First 1
                    if ($we) {
                        $dest = Join-Path $ubcStage $we.Name
                        [System.IO.Compression.ZipFileExtensions]::ExtractToFile($we, $dest, $true)
                        $ubcWhl = Get-Item $dest
                        Info "从发布 zip 取出第二份 wheel: $($ubcZip.Name) -> $($we.Name)"
                    }
                } finally { $z2.Dispose() }
            } catch { Warn "从 $($ubcZip.Name) 取 whl 失败: $($_.Exception.Message)" }
        }
    }

    if (-not $ubcWhl) {
        Warn '未找到 usb_burn_cli（*.whl 或 *.zip），跳过第二份包。'
        Warn ' 请用 -BurnCliWheel <路径> 指定，或把 usb_burn_cli-*.zip / *.whl 放到 scripts\ 目录。'
        Warn '  没有它时 scsi-upgrade-mcp 烧录会报 usb_burn_cli not found。'
    } else {
        Info "第二份 wheel: $($ubcWhl.FullName)"
        if ($ubcWhl.Name -match '^usb_burn_cli-([^-]+)-') { $ubcVer = $Matches[1] } else { $ubcVer = $null }

        # 版本比对：已装 == wheel → 跳过（-Force 除外）
        $installedBurn = Get-InstalledVersion $venvPy 'usb_burn_cli'
        $needBurn = $false
        if ($Force) {
            $needBurn = $true
            Info "指定 -Force：强制重装 ②（已装 $installedBurn）"
        } elseif (-not $installedBurn) {
            $needBurn = $true
            Info "② usb_burn_cli：未安装 → 安装 $ubcVer"
        } elseif ($installedBurn -and $installedBurn.Contains(',')) {
            $needBurn = $true
            Warn "② usb_burn_cli：检测到多版本共存（$installedBurn）→ 重装修复"
        } elseif ($ubcVer -and $installedBurn -ne $ubcVer) {
            $needBurn = $true
            Info "② usb_burn_cli：版本不一致（已装 $installedBurn，待装 $ubcVer）→ 安装"
        } else {
            Info "② usb_burn_cli：版本一致（已装 $installedBurn = wheel $ubcVer）→ 跳过安装"
        }
        $forceBurn = $Force -or ($installedBurn -and $installedBurn.Contains(','))

        if (-not $needBurn) {
            # 同版本也要确认包内二进制还在，否则 import/取路径会失败
            & $venvPy -c "import usb_burn_cli.cli" 2>$null
            if ($LASTEXITCODE -ne 0) {
                Warn '② 已装同版本但模块 import 失败，改为重装。'
                $forceBurn = $true   # 同上
                $needBurn = $true
            }
        }

        if (-not $needBurn) {
            Ok '跳过 ② 安装（已是最新版本）'
        } else {
        if ($Offline) {
            $ubcArgs = @('install', $ubcWhl.FullName, '--no-index', '--find-links', $offlineSource, '--disable-pip-version-check')
        } else {
            $ubcArgs = @('install', $ubcWhl.FullName, '--index-url', $IndexUrl, '--trusted-host', $TrustedHost, '--disable-pip-version-check')
        }
        if ($forceBurn) { $ubcArgs += '--force-reinstall' }
        # usb_burn_cli 无外部依赖，--no-deps 避免无网时再去解析索引
        $ubcArgs += '--no-deps'

        Info ('pip ' + ($ubcArgs -join ' '))
        & $venvPy -m pip @ubcArgs
        if ($LASTEXITCODE -ne 0) {
            Fail 'usb_burn_cli 安装失败（第二份 wheel）。检查 whl 是否完整、是否与主包同一个 venv。'
        }
        Ok 'usb_burn_cli 安装完成（同一 venv）'
        }

        # 取包内二进制真实路径：可直接作为 anyka-dev-mcp set --cli-path 的值
        $binPath = (& $venvPy -c "import usb_burn_cli.cli as c;b=c.select_binary();print(b if b else '')" 2>$null)
        if ($binPath -and (Test-Path $binPath.Trim())) {
            $burnCliBin = $binPath.Trim()
            Ok "烧录 CLI 二进制: $burnCliBin"
        } else {
            Warn '本平台无内置二进制（usb_burn_cli 仅支持 Windows / Linux x86-64 / RPi aarch64）。'
        }
        $ubcShow = (& $venvPy -m pip show usb_burn_cli --disable-pip-version-check 2>$null) -join "`n"
        # 注意：usb_burn_cli.exe --version 打的是**二进制自身的编译版本**（构建时写死），
        # 不等于 wheel 包版本；校验包版本必须用 dist-info 元数据。
        $afterBurn = Get-InstalledVersion $venvPy 'usb_burn_cli'
        if ($afterBurn) {
            if ($afterBurn.Contains(',')) { Warn "② 装完仍检测到多版本共存（$afterBurn），建议手工删除多余 dist-info。" }
            $burnCliVer = ($afterBurn -split ',')[-1]
        } elseif ($ubcShow -match 'Version:\s*(\S+)') {
            $burnCliVer = $Matches[1]
        }
        if ($ubcVer -and $burnCliVer -and $ubcVer -ne $burnCliVer) {
            Fail "usb_burn_cli 版本不一致：wheel 是 $ubcVer，venv 里实际是 $burnCliVer（试 -Force 重装）。"
        }
    }
}

# --------------------------------------------------------------------------
# 5c. Windows YMODEM 工具：pip 包 ymodem + sb/rb 入口（U-Boot UART 升级需要）
#     装进同一个 venv；MCP 通过 shutil.which("sb") 找命令。
# --------------------------------------------------------------------------
$ymodemVer = $null
$sbOk = $false
$sbChanged = $false   # 本次是否真的装了/重装了 ymodem 或 sb/rb（用于结尾摘要）
$sbSkipInstall = $false
$sbShimDir = Join-Path (Split-Path -Parent $PSCommandPath) 'windows-ymodem'

if ($SkipYmodem) {
    Warn '已指定 -SkipYmodem：不安装 ymodem / sb / rb。U-Boot UART(YMODEM) 升级将不可用（USB/TFTP 不受影响）。'
} elseif (-not (Test-Path $sbShimDir -PathType Container)) {
    Warn "未找到 YMODEM 入口目录 $sbShimDir，跳过 sb/rb 安装；UART 升级需自行准备 sb。"
} else {
    # (1) 纯 Python 的 ymodem 包（按需装；不在 MCP 的主依赖里）
    $ymInstalled = Get-InstalledVersion $venvPy 'ymodem'
    if ($ymInstalled -and -not $Force) {
        Info "ymodem：已安装 $ymInstalled → 跳过"
        $ymodemVer = ($ymInstalled -split ',')[-1]
    } else {
        if ($Offline) {
            $ymWheel = Get-ChildItem $offlineSource -Filter 'ymodem-*.whl' -File -ErrorAction SilentlyContinue |
                       Sort-Object LastWriteTime -Descending | Select-Object -First 1
            if (-not $ymWheel) {
                Warn "离线目录 $offlineSource 缺 ymodem wheel；跳过 ymodem，UART 升级将不可用。"
                Warn '  请在联网机器重跑 download_offline_packages.ps1（本版本会带上 ymodem/setuptools/wheel）。'
            }
        }
        if (-not $Offline -or $ymWheel) {
            if ($Offline) {
                $ymArgs = @('install', $ymWheel.FullName, '--no-index', '--find-links', $offlineSource, '--disable-pip-version-check')
            } else {
                $ymArgs = @('install', 'ymodem', '--index-url', $IndexUrl, '--trusted-host', $TrustedHost, '--disable-pip-version-check')
            }
            Info ('pip ' + ($ymArgs -join ' '))
            & $venvPy -m pip @ymArgs
            if ($LASTEXITCODE -ne 0) {
                Warn 'ymodem 安装失败：UART(YMODEM) 升级将不可用（USB/TFTP 不受影响）。'
            } else { $sbChanged = $true }
        }
        $ymAfter = Get-InstalledVersion $venvPy 'ymodem'
        if ($ymAfter) { $ymodemVer = ($ymAfter -split ',')[-1] }
    }

    # (2) 本 skill 自带的 sb/rb 入口（console scripts -> Scripts\sb.exe / rb.exe）
    if ($ymodemVer) {
        $sbShimExpected = $null
        $sbPyproject = Join-Path $sbShimDir 'pyproject.toml'
        if (Test-Path $sbPyproject) {
            $m = [regex]::Match([System.IO.File]::ReadAllText($sbPyproject), '(?m)^version\s*=\s*"([^"]+)"')
            if ($m.Success) { $sbShimExpected = $m.Groups[1].Value }
        }
        $sbShimInstalled = Get-InstalledVersion $venvPy 'anyka-sb-shim'
        if ($sbShimInstalled) { $sbShimInstalled = ($sbShimInstalled -split ',')[-1] }
        $sbExePre = Join-Path $VenvDir 'Scripts\sb.exe'
        $rbExePre = Join-Path $VenvDir 'Scripts\rb.exe'
        if ($sbShimExpected -and ($sbShimInstalled -eq $sbShimExpected) -and
            (Test-Path $sbExePre) -and (Test-Path $rbExePre) -and (-not $Force)) {
            Info "sb/rb 入口：已安装 anyka-sb-shim $sbShimInstalled → 跳过"
            $sbShimInstalled = $sbShimExpected
            $sbSkipInstall = $true
        } else {
            $sbSkipInstall = $false
        }
    }
    if ($ymodemVer -and (-not $sbSkipInstall)) {
        $sbArgs = @('install', $sbShimDir, '--no-deps', '--disable-pip-version-check')
        if ($Offline) {
            $sbArgs += @('--no-index', '--find-links', $offlineSource)
        } else {
            $sbArgs += @('--index-url', $IndexUrl, '--trusted-host', $TrustedHost)
        }
        Info ('pip ' + ($sbArgs -join ' '))
        & $venvPy -m pip @sbArgs
        if ($LASTEXITCODE -ne 0) {
            Warn 'sb/rb 入口安装失败（本地包构建失败）。'
            if ($Offline) { Warn '  离线模式缺构建依赖时：确保离线目录含 setuptools / wheel wheel。' }
        } else { $sbChanged = $true }
    }

    # (3) 校验：import ymodem + sb.exe 存在 + 在 PATH 中
    $sbExe = Join-Path $VenvDir 'Scripts\sb.exe'
    $rbExe = Join-Path $VenvDir 'Scripts\rb.exe'
    & $venvPy -c "import ymodem" 2>$null
    $ymImportOk = ($LASTEXITCODE -eq 0)
    if ($ymImportOk -and (Test-Path $sbExe) -and (Test-Path $rbExe)) {
        $sbOk = $true
        Ok "YMODEM 工具就绪：ymodem $ymodemVer，sb/rb -> $($VenvDir)\Scripts"
        if (-not (Get-Command sb -ErrorAction SilentlyContinue)) {
            Warn "sb 不在当前 PATH 中。UART 升级前请把 $VenvDir\Scripts 加入用户 PATH，"
            Warn '  然后重启 MCP 服务（anyka-dev-mcp stop / start），否则 loady 会报找不到 sb。'
        }
    } else {
        if (-not $ymImportOk) { Warn 'import ymodem 失败。' }
        if (-not (Test-Path $sbExe)) { Warn "未生成 $sbExe。" }
        Warn 'YMODEM 工具未完全就绪：UART(YMODEM) 升级不可用（USB/TFTP 不受影响）。'
    }
}

# --------------------------------------------------------------------------
# 6. 自检
# --------------------------------------------------------------------------
$show = (& $venvPy -m pip show anyka-dev-mcp --disable-pip-version-check 2>$null) -join "`n"
if ($show -notmatch 'Version:\s*(\S+)') { Fail 'pip show 查不到 anyka-dev-mcp，安装可能未生效。' }
$verFromPip = $Matches[1]
$afterMain = Get-InstalledVersion $venvPy 'anyka-dev-mcp'
if ($afterMain) {
    if ($afterMain.Contains(',')) { Warn "① 装完仍检测到多版本共存（$afterMain），建议手工删除多余 dist-info。" }
    $ver = ($afterMain -split ',')[-1]
} else {
    $ver = $verFromPip
}
Ok "已安装 anyka-dev-mcp $ver"
if ($expectedVer -and $ver -ne $expectedVer) {
    Fail "版本不一致：wheel 是 $expectedVer，pip show 显示 $ver。多半是已装旧包被跳过，补 -Force 重装。"
}

& $venvPy -c "import anyka_mcp_launcher, uart_log_debug_mcp, importlib.util as u; __import__('uboot_upgrade_fw_mcp' if u.find_spec('uboot_upgrade_fw_mcp') else 'scsi_upgrade_mcp'); print('imports ok')" 2>$null
if ($LASTEXITCODE -ne 0) {
    Fail '模块 import 失败（常见原因：mcp 1.x/2.x 不匹配，先 pip install "mcp>=2.0" 再重装）。'
}
Ok '三个模块 import 正常'

$cli = Join-Path $VenvDir 'Scripts\anyka-dev-mcp.exe'
if (Test-Path $cli) {
    $cliVer = & $cli --version 2>$null
    Ok "$cliVer"
} else {
    Warn "未找到 $cli（console script 未生成？）"
}
foreach ($s in @('scsi-upgrade-mcp.exe', 'uart-log-debug-mcp.exe')) {
    if (Test-Path (Join-Path $VenvDir "Scripts\$s")) { Ok "已生成 $s" } else { Warn "缺少 $s" }
}

# 第二份 wheel 的自检
if ($burnCliVer) {
    $ubcExe = Join-Path $VenvDir 'Scripts\usb_burn_cli.exe'
    if (Test-Path $ubcExe) {
        $ubcLine = & $ubcExe --version 2>$null
        Ok "usb_burn_cli $burnCliVer（$ubcLine）"
    } else {
        Ok "usb_burn_cli $burnCliVer（console script 未生成）"
    }
} elseif (-not $SkipBurnCli) {
    Warn 'usb_burn_cli 未安装：烧录会报 usb_burn_cli not found。'
}

if ($extractDir -and (Test-Path $extractDir)) { Remove-Item $extractDir -Recurse -Force -ErrorAction SilentlyContinue }

# --------------------------------------------------------------------------
# 7. 后续步骤
# --------------------------------------------------------------------------
Write-Host ''
Sync-Encoding
Write-Host '========== 安装完成 ==========' -ForegroundColor Green
if ($needMain) {
    Write-Host "  ① anyka-dev-mcp $ver        本次安装（wheel $($whl.Name)）" -ForegroundColor Cyan
} else {
    Write-Host "  ① anyka-dev-mcp $ver        已是最新，本次跳过" -ForegroundColor DarkGray
}
if ($burnCliVer) {
    if ($needBurn) {
        Write-Host "  ② usb_burn_cli  $burnCliVer        本次安装（wheel $($ubcWhl.Name)）" -ForegroundColor Cyan
    } else {
        Write-Host "  ② usb_burn_cli  $burnCliVer        已是最新，本次跳过" -ForegroundColor DarkGray
    }
} else {
    Write-Host '  ② usb_burn_cli  未安装（-SkipBurnCli 或未找到 whl）' -ForegroundColor Yellow
}
if ($sbOk) {
    $sbState = if ($sbChanged) { '本次安装' } else { '已就绪' }
    Write-Host "  ③ ymodem/sb      ymodem $ymodemVer        sb.exe / rb.exe $sbState" -ForegroundColor Cyan
} elseif ($SkipYmodem) {
    Write-Host '  ③ ymodem/sb      已跳过（-SkipYmodem）：UART(YMODEM) 升级不可用' -ForegroundColor Yellow
} else {
    Write-Host '  ③ ymodem/sb      未就绪：UART(YMODEM) 升级不可用（USB/TFTP 不受影响）' -ForegroundColor Yellow
}
if ((-not $needMain) -and ($burnCliVer) -and (-not $needBurn) -and (-not $sbChanged) -and ($sbOk -or $SkipYmodem)) {
    Write-Host '  三部分均已是最新版本，本次未做任何变更。' -ForegroundColor Green
}
Write-Host "  两个包均装在同一个 venv：$venvPy" -ForegroundColor Cyan
Write-Host "  安装环境：Python $chosenVer" -ForegroundColor Cyan
Write-Host "  安装方式：$(if ($Offline) { '离线（--no-index --find-links，无任何网络访问）' } elseif ($reqUsed) { '在线 + requirements.txt 清单' } else { '在线（pip 自动解析依赖）' })" -ForegroundColor Cyan
if ($Offline) {
    Write-Host "  离线包目录：$offlineSource" -ForegroundColor Cyan
} else {
    Write-Host '  依赖清单：scripts\requirements.txt（无网机器请先跑 download_offline_packages.ps1）' -ForegroundColor Cyan
}
Write-Host ''
Write-Host '接下来（详见 SKILL.md「安装后必做的四步」）：' -ForegroundColor Cyan
Write-Host '  1) 准备 assets 目录（config_uboot_nor.txt / SDK_CPU_DDR2.ini / producer_39xx.bin / env_uboot.img / zerofile）'
if ($burnCliBin) {
    Write-Host '     —— CLI 二进制已由 usb_burn_cli 包提供，无需自行构建 ——'
    Write-Host "  2) 配置:  `"$cli`" set --assets-dir <assets> --cli-path `"$burnCliBin`" --serial COMx"
} else {
    Write-Host "  2) 配置:  `"$cli`" set --assets-dir <assets> --cli-path <usb_burn_cli 路径> --serial COMx"
}
Write-Host '     注意：assets 目录须让用户指定（烧录 config 默认取其下 config_uboot_nor.txt）；串口先枚举本机端口再让用户选，<assets>/COMx 仅为占位（见 SKILL.md「第 3 步详解」）' -ForegroundColor Yellow
Write-Host "  3) 启动:  `"$cli`" start    状态:  `"$cli`" status"
Write-Host '  4) 接入 Claude Code: claude mcp add --transport sse scsi-upgrade http://127.0.0.1:8765/sse'
Write-Host '     （stdio 方式无需先 start，见 SKILL.md「接入 Claude Code」方式 B）'
Write-Host ''
Write-Host "venv 命令目录: $VenvDir\Scripts" -ForegroundColor DarkGray
exit 0
