#!/usr/bin/env bash
# =============================================================================
# install_anyka_dev_mcp.sh —— Anyka 烧录/串口升级 MCP 工具包 · Linux 安装脚本
#
# 与 install_anyka_dev_mcp.ps1 逻辑对齐（Windows 版），两份 wheel 装进同一个 venv：
#   1. anyka-dev-mcp （MCP 服务：scsi-upgrade-mcp / uart-log-debug-mcp + 启动器）
#   2. usb_burn_cli  （烧录 CLI，内置 Linux x86-64 / RPi aarch64 二进制）
#
# 版本号不写死：一律从 --package-dir 或本脚本所在目录的实际包读，与已装版本比对后
# 决定装或跳过（不一致或没装过 → 装；一致 → 跳过）。
#
# 执行动作：
#   1. 定位发布包（zip 或 whl）并解压到临时目录
#   2. 用 SHA256SUMS 校验 whl / VERSION.txt
#   3. 校验 Python 版本落在 3.10 ~ 3.13（主包要求 >=3.10,<3.14）
#   4. 创建（或复用）venv
#   5. 版本比对：已装版本 == wheel 版本 → 跳过；不一致或未装 → 安装（两份各自判断）
#   6. 安装后 import 自检 + 输出 usb_burn_cli 二进制路径（即 --cli-path 应填值）
#   7. Linux：自动配置烧录权限（udev 规则 + setcap）；无 sudo 时改为打印命令
#
# 不修改已有 ~/.anyka-mcp/config.json。
#
# 用法：见 --help
# =============================================================================

set -uo pipefail

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
SELF="${SCRIPT_DIR}/$(basename -- "${BASH_SOURCE[0]}")"

# ---------------------------------------------------------------------------
# 输出
# ---------------------------------------------------------------------------
if [ -t 1 ]; then
    C_INFO=$'\033[36m'; C_OK=$'\033[32m'; C_WARN=$'\033[33m'; C_OFF=$'\033[0m'
else
    C_INFO=''; C_OK=''; C_WARN=''; C_OFF=''
fi

info() { printf '%s[INFO]%s %s\n' "$C_INFO" "$C_OFF" "$*"; }
ok()   { printf '%s[ OK ]%s %s\n' "$C_OK"   "$C_OFF" "$*"; }
warn() { printf '%s[WARN]%s %s\n' "$C_WARN" "$C_OFF" "$*" >&2; }
say()  { printf '%s\n' "$*"; }
fail() { printf '%s[FAIL]%s %s\n' "$C_WARN" "$C_OFF" "$*" >&2; exit 1; }

# ---------------------------------------------------------------------------
# 默认参数
# ---------------------------------------------------------------------------
PKG_DIR=""
VENV_DIR="${HOME}/.anyka-dev-mcp-venv"
FORCE=0
WITH_PSUTIL=0
USE_REQ=0
SKIP_BURN=0
BURN_CLI_WHEEL=""
OFFLINE=0
OFFLINE_DIR=""
REQ_FILE=""
INDEX_URL="${ANYKA_INDEX_URL:-http://172.29.5.180:8681/repository/pypi-proxy2/simple}"
TRUSTED_HOST="${ANYKA_TRUSTED_HOST:-172.29.5.180}"
PYTHON_EXE=""
VENV_PY=""
SKIP_PERMS=0
UDEV_RULE_FILE="/etc/udev/rules.d/99-anyka-usb-burn.rules"

# 用于解压 zip / 校验 sha256 的兜底解释器。
# 不能直接写 python3：某些环境 python3 是失效的壳（如 Windows 的 Store 别名），
# 所以逐个试着真跑一句 import 才认。
PY3=""
detect_py3() {
    local c
    for c in python3 python; do
        if "$c" -c 'import sys' >/dev/null 2>&1; then PY3=$c; return 0; fi
    done
    PY3=""
    return 1
}

usage() {
    cat <<'EOF'
用法: install_anyka_dev_mcp.sh [选项]

  -p, --package-dir DIR      zip / whl 所在目录（默认自动查找本脚本目录、其上级、上级的 scripts/）
  -v, --venv-dir DIR         venv 目录（默认 ~/.anyka-dev-mcp-venv）
  -f, --force                强制重装/换包（即使已装版本与 wheel 一致）
      --with-psutil          额外安装 psutil（提升 stop/status 进程校验精度，官方推荐）
      --use-requirements     先按 requirements.txt 预装依赖，再 --no-deps 装主包
      --skip-burn-cli        跳过第二份 wheel（usb_burn_cli）
      --burn-cli-wheel FILE  指定 usb_burn_cli 的 whl（默认自动找，含从发布 zip 内提取）
      --offline              离线模式：不升级 pip、不联网，只从 --offline-dir 装
      --offline-dir DIR      离线包目录（含主 whl 与全部依赖 wheel）
      --requirements-file F  requirements.txt 路径（配合 --use-requirements）
  -i, --index-url URL        pip 索引源（默认内网 29 网段 pypi-proxy2）
      --trusted-host HOST    信任的 host（默认 172.29.5.180）
      --python PATH          指定 Python 解释器（3.10~3.13）
      --skip-permissions     不自动配置烧录权限（udev + setcap），只打印命令
  -h, --help                 显示本帮助

说明：默认不需要 --force。脚本会比对版本——未安装 → 装；版本不一致 → 装；
      版本一致 → 跳过（仅做 import 自检确认环境没坏）。
EOF
}

parse_args() {
    while [ $# -gt 0 ]; do
        case "$1" in
            -p|--package-dir)     PKG_DIR="${2:-}"; shift 2 ;;
            -v|--venv-dir)        VENV_DIR="${2:-}"; shift 2 ;;
            -f|--force)           FORCE=1; shift ;;
            --with-psutil)        WITH_PSUTIL=1; shift ;;
            --use-requirements)   USE_REQ=1; shift ;;
            --skip-burn-cli)      SKIP_BURN=1; shift ;;
            --burn-cli-wheel)     BURN_CLI_WHEEL="${2:-}"; shift 2 ;;
            --offline)            OFFLINE=1; shift ;;
            --offline-dir)        OFFLINE_DIR="${2:-}"; shift 2 ;;
            --requirements-file)  REQ_FILE="${2:-}"; shift 2 ;;
            -i|--index-url)       INDEX_URL="${2:-}"; shift 2 ;;
            --trusted-host)       TRUSTED_HOST="${2:-}"; shift 2 ;;
            --python)             PYTHON_EXE="${2:-}"; shift 2 ;;
            --skip-permissions)   SKIP_PERMS=1; shift ;;
            -h|--help)            usage; exit 0 ;;
            *)                    usage >&2; fail "未知参数: $1" ;;
        esac
    done
}

# ---------------------------------------------------------------------------
# Python 版本探测 / 比较
# ---------------------------------------------------------------------------
# 注意：传给 python -c 的代码统一用单引号包裹，内部只用双引号，避免 shell 展开
PY_PROBE='import sys;print("{}.{}.{}".format(*sys.version_info[:3]))'

py_version() {           # 输出可用的 x.y.z，否则输出空
    local exe=$1 out
    [ -x "$exe" ] || return 0
    out=$("$exe" -c "$PY_PROBE" 2>/dev/null) || return 0
    printf '%s' "$out"
}

ver_ge() {               # $1 >= $2 ?
    [ "$(printf '%s\n%s\n' "$1" "$2" | sort -V | head -n1)" = "$2" ]
}

py_ok() {                # 3.10 <= v < 3.14
    local v=$1
    [ -n "$v" ] || return 1
    ver_ge "$v" "3.10" && ! ver_ge "$v" "3.14"
}

# 查 venv 里已装包版本。输出：空（未安装）/ 版本 / 逗号分隔（多版本共存）
VER_PROBE='import sys;from importlib.metadata import distributions as D;n="__PKG__";vs=sorted({str(d.version) for d in D() if (d.metadata["Name"] or "").lower().replace("_","-")==n.lower().replace("_","-")});print(",".join(vs))'

installed_version() {
    local py=$1 name=$2 code out
    code=${VER_PROBE//__PKG__/$name}
    out=$("$py" -c "$code" 2>/dev/null) || return 0
    printf '%s' "$out"
}

# ---------------------------------------------------------------------------
# 文件工具
# ---------------------------------------------------------------------------
hash_file() {            # 输出小写 sha256
    local f=$1
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum "$f" | awk '{print tolower($1)}'
    elif command -v shasum >/dev/null 2>&1; then
        shasum -a 256 "$f" | awk '{print tolower($1)}'
    else
        [ -n "$PY3" ] || { fail '既没有 sha256sum / shasum 也没有可用的 python，无法校验文件哈希。'; }
        "$PY3" -c 'import hashlib,sys;print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())' "$f"
    fi
}

# 临时目录统一登记，退出时（含 fail 退出）自动清理
# 注意：不能用 $(new_temp) 形式——命令替换在子 shell 里跑，数组登记会丢。
# 用法：new_temp prefix && dir=$NEW_TEMP
TEMP_DIRS=()
NEW_TEMP=""
new_temp() {             # new_temp <前缀> → 创建临时目录，路径存到 $NEW_TEMP
    NEW_TEMP=$(mktemp -d "${TMPDIR:-/tmp}/$1-XXXXXX") || { NEW_TEMP=""; fail "无法创建临时目录（${TMPDIR:-/tmp}）"; }
    TEMP_DIRS+=("$NEW_TEMP")
    return 0
}
cleanup() {
    local d
    for d in ${TEMP_DIRS[@]+"${TEMP_DIRS[@]}"}; do
        [ -n "$d" ] && [ -d "$d" ] && rm -rf -- "$d" 2>/dev/null
    done
    return 0
}

pick_latest() {          # pick_latest <目录> <通配符> → 取 mtime 最新的一个（无则输出空）
    local dir=$1 pat=$2 f t best="" bestt=0
    for f in "$dir"/$pat; do
        [ -e "$f" ] || continue
        [ -f "$f" ] || continue
        t=$(stat -c %Y "$f" 2>/dev/null || echo 0)
        if [ "$t" -gt "$bestt" ]; then bestt=$t; best=$f; fi
    done
    printf '%s' "$best"
}

extract_zip() {          # extract_zip <zip> <目标目录>
    local zip=$1 dest=$2
    mkdir -p "$dest" || return 1
    if command -v unzip >/dev/null 2>&1; then
        unzip -q -o "$zip" -d "$dest"
    else
        [ -n "$PY3" ] || { fail '既没有 unzip 也没有可用的 python，无法解压 zip。请先 sudo apt install unzip。'; }
        "$PY3" -c 'import sys,zipfile;zipfile.ZipFile(sys.argv[1]).extractall(sys.argv[2])' "$zip" "$dest"
    fi
}

# 从 zip 内取出匹配的成员到目标目录（用于 ② 的发布 zip）
extract_member_from_zip() {   # <zip> <成员名前缀> <目标目录>
    local zip=$1 prefix=$2 dest=$3 name
    [ -n "$PY3" ] || { fail "无法读取 zip 内的 wheel（需要一个可用的 python）。请改用 unzip 手工解压后再用 --burn-cli-wheel 指定。"; }
    name=$("$PY3" - "$zip" "$prefix" <<'PY'
import sys, zipfile
z = zipfile.ZipFile(sys.argv[1])
cands = [n for n in z.namelist() if n.split('/')[-1].startswith(sys.argv[2]) and n.endswith('.whl')]
print(sorted(cands)[-1] if cands else '')
PY
)
    [ -n "$name" ] || return 1
    "$PY3" - "$zip" "$name" "$dest" <<'PY'
import sys, zipfile, os
z = zipfile.ZipFile(sys.argv[1])
dest = os.path.join(sys.argv[3], os.path.basename(sys.argv[2]))
with z.open(sys.argv[2]) as src, open(dest, 'wb') as dst:
    dst.write(src.read())
PY
    printf '%s' "$dest/$(basename -- "$name")"
}

# ---------------------------------------------------------------------------
# 1. 定位 whl / zip
# ---------------------------------------------------------------------------
locate_package() {
    if [ -z "$PKG_DIR" ]; then
        local cands=()
        if [ "$OFFLINE" = 1 ] && [ -n "$OFFLINE_DIR" ]; then cands+=("$OFFLINE_DIR"); fi
        if [ "$OFFLINE" = 1 ] && [ -z "$OFFLINE_DIR" ]; then
            cands+=("${SCRIPT_DIR}/offline_packages" "$(dirname -- "$SCRIPT_DIR")/offline_packages")
        fi
        cands+=("${SCRIPT_DIR}/scripts" "$(dirname -- "$SCRIPT_DIR")" "$SCRIPT_DIR")
        local c
        for c in "${cands[@]}"; do
            [ -d "$c" ] || continue
            if [ -n "$(pick_latest "$c" 'anyka_dev_mcp-*.whl')" ] || \
               [ -n "$(pick_latest "$c" 'anyka-dev-mcp-*.zip')" ]; then
                PKG_DIR=$c; break
            fi
        done
    fi
    [ -n "$PKG_DIR" ] && [ -d "$PKG_DIR" ] || \
        fail "找不到发布包目录，请用 --package-dir 指定 zip / whl 所在目录。"
    WORK_DIR=$(cd -- "$PKG_DIR" && pwd)
}

# ---------------------------------------------------------------------------
# 2. SHA256SUMS 校验
# ---------------------------------------------------------------------------
verify_sums() {          # $1 = whl 所在目录
    local dir=$1 sums expect name target actual bad=() checked=0 line
    sums=$(ls -1 "$dir"/SHA256SUMS 2>/dev/null | head -n1)
    if [ -z "$sums" ]; then
        warn '未找到 SHA256SUMS，跳过完整性校验。'
        return 0
    fi
    while IFS= read -r line; do
        # 格式：<64位hex> [ *]<文件名>
        if ! printf '%s' "$line" | grep -Eq '^[[:space:]]*[0-9a-fA-F]{64}[[:space:]]+'; then continue; fi
        expect=$(printf '%s' "$line" | awk '{print tolower($1)}')
        name=$(printf '%s' "$line" | sed -E 's/^[[:space:]]*[0-9a-fA-F]{64}[[:space:]]+\*?//; s/[[:space:]]+$//')
        name=${name#./}
        target="$dir/$name"
        if [ ! -f "$target" ]; then warn "SHA256SUMS 列出的 $name 不存在，跳过"; continue; fi
        actual=$(hash_file "$target")
        checked=$((checked + 1))
        if [ "$actual" = "$expect" ]; then ok "sha256 通过: $name"; else bad+=("$name"); fi
    done < "$sums"
    if [ ${#bad[@]} -gt 0 ]; then
        fail "文件校验失败（可能损坏或被篡改）: ${bad[*]}"
    fi
    [ "$checked" -eq 0 ] && warn 'SHA256SUMS 内容无法解析，跳过校验。'
    return 0
}

resolve_whl() {          # 输出 whl 路径；必要时解压 zip
    local whl zip stage
    whl=$(pick_latest "$WORK_DIR" 'anyka_dev_mcp-*.whl')
    if [ -z "$whl" ]; then
        zip=$(pick_latest "$WORK_DIR" 'anyka-dev-mcp-*.zip')
        [ -n "$zip" ] || fail "目录 $WORK_DIR 下既没有 anyka_dev_mcp-*.whl 也没有 anyka-dev-mcp-*.zip。"
        new_temp anyka-dev-mcp-install || fail '无法创建临时目录。'
        stage=$NEW_TEMP
        info "解压 $(basename -- "$zip") -> $stage"
        extract_zip "$zip" "$stage" || fail "解压失败: $zip"
        whl=$(pick_latest "$stage" 'anyka_dev_mcp-*.whl')
        if [ -z "$whl" ]; then
            # zip 内可能带一层子目录
            whl=$(find "$stage" -type f -name 'anyka_dev_mcp-*.whl' | sort | tail -n1)
        fi
        [ -n "$whl" ] || fail 'zip 内没有 anyka_dev_mcp-*.whl，请确认拿到的是发布包而不是源码包。'
        EXTRACT_DIR=$stage
    fi
    WHL=$whl
    info "wheel: $WHL"
}

# ---------------------------------------------------------------------------
# 3. 挑选 3.10 ~ 3.13 解释器
# ---------------------------------------------------------------------------
pick_python() {
    local candidates=() c v seen="" found=() chosen="" chosen_ver=""
    if [ -n "$PYTHON_EXE" ]; then candidates+=("$PYTHON_EXE"); fi
    for v in 3.13 3.12 3.11 3.10; do
        candidates+=("/usr/bin/python$v" "/usr/local/bin/python$v")
        c=$(command -v "python$v" 2>/dev/null) && candidates+=("$c")
    done
    for c in python3 python; do
        v=$(command -v "$c" 2>/dev/null) && candidates+=("$v")
    done

    for c in "${candidates[@]}"; do
        [ -n "$c" ] || continue
        case "|$seen|" in *"|$c|"*) continue ;; esac
        seen="$seen|$c"
        [ -x "$c" ] || continue
        v=$(py_version "$c")
        [ -n "$v" ] || continue
        found+=("$v  ->  $c")
        if [ -n "$chosen" ]; then continue; fi
        if py_ok "$v"; then
            chosen=$c; chosen_ver=$v
        else
            warn "跳过 $c（Python $v 不在 3.10~3.13）"
        fi
    done

    if [ -z "$chosen" ]; then
        say ''
        if [ ${#found[@]} -gt 0 ]; then
            printf '%s本机检测到的 Python：%s\n' "$C_WARN" "$C_OFF" >&2
            for c in "${found[@]}"; do printf '    Python %s\n' "$c" >&2; done
            fail "以上版本均在支持范围之外。主包 anyka_dev_mcp 要求 Python 3.10~3.13（requires-python = >=3.10,<3.14，3.14+ 装不上），本 skill 已验证的是 3.11.9。请安装 Python 3.12（推荐）或 3.11，再用 --python <路径> 重新执行。"
        else
            fail '本机未找到任何可用的 Python。请安装 Python 3.12（推荐）或 3.11（3.10~3.13 均可，3.14+ 不支持），再用 --python <路径> 指定。'
        fi
    fi

    CHOSEN_PY=$chosen
    CHOSEN_VER=$chosen_ver
    ok "解释器: $CHOSEN_PY (Python $CHOSEN_VER) —— 本包要求 3.10~3.13，本 skill 实测版本为 3.11.9"
}

# ---------------------------------------------------------------------------
# 4. venv
# ---------------------------------------------------------------------------
ensure_venv() {
    VENV_PY="${VENV_DIR}/bin/python"
    if [ -x "$VENV_PY" ]; then
        local vv
        vv=$(py_version "$VENV_PY")
        if py_ok "$vv"; then
            info "复用已有 venv: $VENV_DIR (Python $vv)"
            CHOSEN_VER=$vv
        else
            fail "已有 venv $VENV_DIR 的 Python 是 ${vv:-未知}，不在 3.10~3.13（本包要求 >=3.10,<3.14）。可删除该目录重新创建：rm -rf \"$VENV_DIR\"，或用 --venv-dir 指定其他目录。"
        fi
    else
        info "创建 venv: $VENV_DIR"
        "$CHOSEN_PY" -m venv "$VENV_DIR" || fail 'venv 创建失败（Debian/Ubuntu 可能缺 python3-venv，先 sudo apt install python3-venv）。'
        [ -x "$VENV_PY" ] || fail 'venv 创建失败：找不到 bin/python。'
        ok "venv 已创建 (Python $CHOSEN_VER)"
    fi
}

# ---------------------------------------------------------------------------
# 5. pip 安装
# ---------------------------------------------------------------------------
resolve_offline_source() {
    local here o all_whl
    OFF_SRC=""
    local cands=()
    if [ -n "$OFFLINE_DIR" ]; then cands+=("$OFFLINE_DIR"); fi
    cands+=("$WORK_DIR" "${SCRIPT_DIR}/offline_packages" "$(dirname -- "$SCRIPT_DIR")/offline_packages")
    for o in "${cands[@]}"; do
        [ -n "$o" ] && [ -d "$o" ] || continue
        # 判定为离线目录：除主 whl 外，至少还有一个依赖 wheel
        all_whl=$(find "$o" -maxdepth 1 -type f -name '*.whl' ! -name 'anyka_dev_mcp-*' | head -n1)
        if [ -n "$all_whl" ]; then OFF_SRC=$(cd -- "$o" && pwd); break; fi
        if [ -n "$OFFLINE_DIR" ] && [ "$(cd -- "$o" && pwd)" = "$(cd -- "$OFFLINE_DIR" 2>/dev/null && pwd)" ]; then
            fail "离线目录 $o 里只有主 whl，没有依赖 wheel。请先在 <有网的机器> 上执行 download_offline_packages.sh 生成完整离线包。"
        fi
    done
    [ -n "$OFF_SRC" ] || fail '离线模式（--offline）：未找到含依赖 wheel 的离线目录。请在有网机器执行 scripts/download_offline_packages.sh，再把生成的 offline_packages 整个拷到本机，并用 --offline-dir 指定。'
    info "离线依赖目录: $OFF_SRC"
    if [ -f "$OFF_SRC/OFFLINE_INFO.txt" ]; then
        local line
        line=$(grep -m1 '^目标 Python' "$OFF_SRC/OFFLINE_INFO.txt" 2>/dev/null || true)
        if [ -n "$line" ]; then ok "离线包信息: $line"; else warn 'OFFLINE_INFO.txt 中无目标 Python 记录。'; fi
    fi
}

pip_install_main() {
    local spec="$WHL"
    [ "$WITH_PSUTIL" = 1 ] && spec="${WHL}[psutil]"
    local args=()

    if [ "$OFFLINE" = 1 ]; then
        args=(install "$spec" --no-index --find-links "$OFF_SRC" --disable-pip-version-check)
        [ "$FORCE_MAIN" = 1 ] && args+=(--force-reinstall)
        info '离线模式：跳过 pip 升级，使用 --no-index --find-links'
        info "pip ${args[*]}"
        "$VENV_PY" -m pip "${args[@]}" || \
            fail '离线安装失败。常见原因：离线包与本机 Python 版本不匹配（wheel 标签如 cp311-manylinux_x86_64 不符）、或离线目录缺依赖 wheel。详见 offline_packages/OFFLINE_INFO.txt。'
        ok 'pip 离线安装完成'
        return 0
    fi

    args=(install "$spec" --index-url "$INDEX_URL" --trusted-host "$TRUSTED_HOST")
    [ "$FORCE_MAIN" = 1 ] && args+=(--force-reinstall)
    [ "$USE_REQ" = 1 ] && args+=(--no-deps)

    "$VENV_PY" -m pip install --upgrade pip --index-url "$INDEX_URL" \
        --trusted-host "$TRUSTED_HOST" --disable-pip-version-check -q 2>/dev/null || \
        warn 'pip 自身升级失败（不影响后续安装，可忽略）'

    if [ "$USE_REQ" = 1 ]; then
        if [ -z "$REQ_FILE" ]; then
            if [ -f "${SCRIPT_DIR}/requirements.txt" ]; then
                REQ_FILE="${SCRIPT_DIR}/requirements.txt"
            elif [ -f "${WORK_DIR}/requirements.txt" ]; then
                REQ_FILE="${WORK_DIR}/requirements.txt"
            fi
        fi
        [ -n "$REQ_FILE" ] && [ -f "$REQ_FILE" ] || \
            fail '指定了 --use-requirements 但找不到 requirements.txt，请用 --requirements-file 给出路径。'
        info "预装依赖（清单）: $REQ_FILE"
        "$VENV_PY" -m pip install -r "$REQ_FILE" --index-url "$INDEX_URL" \
            --trusted-host "$TRUSTED_HOST" || fail '依赖预装失败。检查内网源可达性与 requirements.txt 内容。'
        ok '依赖预装完成'
        REQ_USED=1
    fi

    info "pip ${args[*]}"
    "$VENV_PY" -m pip "${args[@]}" || \
        fail "pip 安装失败。常见原因：Python 版本不符（包要求 3.10~3.13）、内网源不可达（可试 --index-url http://172.29.5.180:8681/repository/pypi-hosted/simple）、源内无 mcp>=2.0。若本机无网，请改用 --offline。"
    ok 'pip 安装完成'
}

# ---------------------------------------------------------------------------
# 5b. 第二份 wheel：usb_burn_cli
# ---------------------------------------------------------------------------
find_burn_whl() {
    local c hit zhit stage
    local cands=()
    if [ -n "$BURN_CLI_WHEEL" ]; then cands+=("$BURN_CLI_WHEEL"); fi
    if [ "$OFFLINE" = 1 ] && [ -n "$OFF_SRC" ]; then cands+=("$OFF_SRC"); fi
    cands+=("$WORK_DIR" "$SCRIPT_DIR")

    for c in "${cands[@]}"; do
        [ -n "$c" ] || continue
        if [ -f "$c" ]; then UBC_WHL=$c; return 0; fi
        [ -d "$c" ] || continue
        hit=$(pick_latest "$c" 'usb_burn_cli-*.whl')
        if [ -n "$hit" ]; then UBC_WHL=$hit; return 0; fi
    done

    # 没有独立 whl → 从发布 zip 里取
    local zips=()
    for c in "${cands[@]}"; do
        [ -n "$c" ] || continue
        if [ -f "$c" ] && [ "${c##*.}" = "zip" ]; then UBC_ZIP=$c; break; fi
        [ -d "$c" ] || continue
        zhit=$(pick_latest "$c" 'usb_burn_cli-*.zip')
        if [ -n "$zhit" ]; then UBC_ZIP=$zhit; break; fi
    done
    if [ -n "$UBC_ZIP" ]; then
        new_temp ubc-whl || return 1
        stage=$NEW_TEMP
        if hit=$(extract_member_from_zip "$UBC_ZIP" 'usb_burn_cli-' "$stage"); then
            UBC_WHL=$hit
            info "从发布 zip 取出第二份 wheel: $(basename -- "$UBC_ZIP") -> $(basename -- "$hit")"
            return 0
        fi
        warn "从 $(basename -- "$UBC_ZIP") 取 whl 失败"
    fi
    return 1
}

install_burn_cli() {
    BURN_CLI_VER=""; BURN_CLI_BIN=""; NEED_BURN=0
    if [ "$SKIP_BURN" = 1 ]; then
        warn '已指定 --skip-burn-cli：不安装 usb_burn_cli。注意 scsi-upgrade-mcp 烧录时需要它，需自行准备 --cli-path。'
        return 0
    fi

    UBC_ZIP=""
    if ! find_burn_whl; then
        warn '未找到 usb_burn_cli（*.whl 或 *.zip），跳过第二份包。'
        warn '  请用 --burn-cli-wheel <路径> 指定，或把 usb_burn_cli-*.zip / *.whl 放到 scripts/ 目录。'
        warn '  没有它时 scsi-upgrade-mcp 烧录会报 usb_burn_cli not found。'
        return 0
    fi
    info "第二份 wheel: $UBC_WHL"

    local ubc_ver installed need_burn=0 force_burn=0 args=()
    ubc_ver=$(basename -- "$UBC_WHL" | sed -nE 's/^usb_burn_cli-([^-]+)-.*/\1/p')

    installed=$(installed_version "$VENV_PY" 'usb_burn_cli')
    if [ "$FORCE" = 1 ]; then
        need_burn=1; info "指定 --force：强制重装 ②（已装 ${installed:-未安装}）"
    elif [ -z "$installed" ]; then
        need_burn=1; info "② usb_burn_cli：未安装 → 安装 ${ubc_ver:-未知版本}"
    elif printf '%s' "$installed" | grep -q ','; then
        need_burn=1; warn "② usb_burn_cli：检测到多版本共存（$installed）→ 重装修复"
    elif [ -n "$ubc_ver" ] && [ "$installed" != "$ubc_ver" ]; then
        need_burn=1; info "② usb_burn_cli：版本不一致（已装 $installed，待装 $ubc_ver）→ 安装"
    else
        info "② usb_burn_cli：版本一致（已装 $installed = wheel $ubc_ver）→ 跳过安装"
    fi
    if [ "$FORCE" = 1 ] || printf '%s' "$installed" | grep -q ','; then force_burn=1; fi

    if [ "$need_burn" = 0 ]; then
        # 同版本也要确认包内可用，否则取路径会失败
        if ! "$VENV_PY" -c 'import usb_burn_cli.cli' 2>/dev/null; then
            warn '② 已装同版本但模块 import 失败，改为重装。'
            force_burn=1; need_burn=1
        fi
    fi

    if [ "$need_burn" = 0 ]; then
        ok '跳过 ② 安装（已是最新版本）'
    else
        if [ "$OFFLINE" = 1 ]; then
            args=(install "$UBC_WHL" --no-index --find-links "$OFF_SRC" --disable-pip-version-check)
        else
            args=(install "$UBC_WHL" --index-url "$INDEX_URL" --trusted-host "$TRUSTED_HOST" --disable-pip-version-check)
        fi
        [ "$force_burn" = 1 ] && args+=(--force-reinstall)
        args+=(--no-deps)   # ② 无外部依赖，避免无网时再去解析索引
        info "pip ${args[*]}"
        "$VENV_PY" -m pip "${args[@]}" || fail 'usb_burn_cli 安装失败（第二份 wheel）。检查 whl 是否完整、是否与主包同一个 venv。'
        ok 'usb_burn_cli 安装完成（同一 venv）'
    fi
    NEED_BURN=$need_burn

    # 取包内二进制真实路径（可直接作为 --cli-path）
    local bin
    bin=$("$VENV_PY" -c 'import usb_burn_cli.cli as c;b=c.select_binary();print(b if b else "")' 2>/dev/null || true)
    if [ -n "$bin" ] && [ -x "$bin" ]; then
        BURN_CLI_BIN=$bin
        ok "烧录 CLI 二进制: $BURN_CLI_BIN"
    elif [ -n "$bin" ] && [ -f "$bin" ]; then
        BURN_CLI_BIN=$bin
        ok "烧录 CLI 二进制: $BURN_CLI_BIN"
    else
        warn '本平台无内置二进制（usb_burn_cli 仅支持 Windows / Linux x86-64 / RPi aarch64）。'
    fi

    # 注意：usb_burn_cli --version 打的是二进制自身编译版本，不等于 wheel 包版本
    local after
    after=$(installed_version "$VENV_PY" 'usb_burn_cli')
    if [ -n "$after" ]; then
        printf '%s' "$after" | grep -q ',' && warn "② 装完仍检测到多版本共存（$after），建议手工删除多余 dist-info。"
        BURN_CLI_VER=${after##*,}
    fi
    if [ -n "$ubc_ver" ] && [ -n "$BURN_CLI_VER" ] && [ "$ubc_ver" != "$BURN_CLI_VER" ]; then
        fail "usb_burn_cli 版本不一致：wheel 是 $ubc_ver，venv 里实际是 $BURN_CLI_VER（试 --force 重装）。"
    fi
}

# ---------------------------------------------------------------------------
# 6. 自检
# ---------------------------------------------------------------------------
self_check() {
    local show ver after
    show=$("$VENV_PY" -m pip show anyka-dev-mcp --disable-pip-version-check 2>/dev/null || true)
    printf '%s' "$show" | grep -q 'Version:' || fail 'pip show 查不到 anyka-dev-mcp，安装可能未生效。'
    ver=$(printf '%s\n' "$show" | sed -nE 's/^Version:[[:space:]]*(\S+).*/\1/p' | head -n1)
    after=$(installed_version "$VENV_PY" 'anyka-dev-mcp')
    if [ -n "$after" ]; then
        printf '%s' "$after" | grep -q ',' && warn "① 装完仍检测到多版本共存（$after），建议手工删除多余 dist-info。"
        ver=${after##*,}
    fi
    ok "已安装 anyka-dev-mcp $ver"
    if [ -n "$EXPECTED_VER" ] && [ "$ver" != "$EXPECTED_VER" ]; then
        fail "版本不一致：wheel 是 $EXPECTED_VER，pip show 显示 $ver。多半是已装旧包被跳过，补 --force 重装。"
    fi
    INSTALLED_VER=$ver

    "$VENV_PY" -c 'import anyka_mcp_launcher, uart_log_debug_mcp, importlib.util as u; __import__("uboot_upgrade_fw_mcp" if u.find_spec("uboot_upgrade_fw_mcp") else "scsi_upgrade_mcp"); print("imports ok")' 2>/dev/null || \
        fail '模块 import 失败（常见原因：mcp 1.x/2.x 不匹配，先 pip install "mcp>=2.0" 再重装）。'
    ok '三个模块 import 正常'

    local s
    for s in anyka-dev-mcp scsi-upgrade-mcp uart-log-debug-mcp; do
        if [ -x "${VENV_DIR}/bin/$s" ]; then ok "已生成 $s"; else warn "缺少 $s"; fi
    done
    if [ -x "${VENV_DIR}/bin/anyka-dev-mcp" ]; then
        ok "$("${VENV_DIR}/bin/anyka-dev-mcp" --version 2>/dev/null || echo anyka-dev-mcp)"
    fi
}

# ---------------------------------------------------------------------------
# 6b. Linux 烧录权限（udev + setcap）
# ---------------------------------------------------------------------------
# 为什么规则里要有 sd*：ROMCODE 设备以 USB Mass Storage 枚举出 /dev/sdX，
# CLI 会去打开它；只有 sg* 规则时 sdX 仍是 root:disk 0660，普通用户照样被拒。
# 为什么两个 VID 都要：2c91 = ROMCODE，04d6 = 烧录/升级态。
write_udev_rule() {
    sudo -n tee "$UDEV_RULE_FILE" >/dev/null 2>&1 <<'EOF'
# Anyka ROMCODE (VID 2c91) and burn/upgrade mode (VID 04d6)
KERNEL=="sg*", ATTRS{idVendor}=="2c91", MODE="0666"
KERNEL=="sg*", ATTRS{idVendor}=="04d6", MODE="0666"
SUBSYSTEM=="block", KERNEL=="sd*", ATTRS{idVendor}=="2c91", MODE="0666"
SUBSYSTEM=="block", KERNEL=="sd*", ATTRS{idVendor}=="04d6", MODE="0666"
EOF
}

confirm_permissions() {
    local bin=$1
    [ -n "$bin" ] || return 0
    [ "$SKIP_PERMS" = 0 ] || { info '指定 --skip-permissions：只打印权限命令，不自动执行。'; return 1; }
    command -v sudo  >/dev/null 2>&1 || { warn '未找到 sudo，跳过权限自动配置。'; return 1; }
    command -v setcap >/dev/null 2>&1 || { warn '未找到 setcap（libcap2-bin），跳过权限自动配置。'; return 1; }
    # -n：非交互。没配免密会立刻失败，而不是卡在密码提示上
    if ! sudo -n true 2>/dev/null; then
        warn '当前用户没有免密 sudo，跳过权限自动配置（改为下方打印命令）。'
        return 1
    fi

    if write_udev_rule; then
        sudo -n udevadm control --reload >/dev/null 2>&1 || warn 'udevadm control --reload 失败。'
        sudo -n udevadm trigger >/dev/null 2>&1 || warn 'udevadm trigger 失败。'
        ok "udev 规则已写入: $UDEV_RULE_FILE"
    else
        warn "写入 $UDEV_RULE_FILE 失败。"
        return 1
    fi

    if sudo -n setcap cap_sys_rawio+ep "$bin" 2>/dev/null; then
        ok "已加 capability: $(getcap "$bin" 2>/dev/null || echo "$bin")"
    else
        warn "setcap 失败：$bin（venv 若在 overlayfs/网络盘上，xattr 不可用）"
        return 1
    fi
    return 0
}

# ---------------------------------------------------------------------------
# 7. 结尾
# ---------------------------------------------------------------------------
summary() {
    say ''
    printf '%s========== 安装完成 ==========%s\n' "$C_OK" "$C_OFF"
    if [ "$NEED_MAIN" = 1 ]; then
        printf '  ① anyka-dev-mcp %s        本次安装（wheel %s）\n' "$INSTALLED_VER" "$(basename -- "$WHL")"
    else
        printf '  ① anyka-dev-mcp %s        已是最新，本次跳过\n' "$INSTALLED_VER"
    fi
    if [ -n "$BURN_CLI_VER" ]; then
        if [ "$NEED_BURN" = 1 ]; then
            printf '  ② usb_burn_cli  %s        本次安装（wheel %s）\n' "$BURN_CLI_VER" "$(basename -- "$UBC_WHL")"
        else
            printf '  ② usb_burn_cli  %s        已是最新，本次跳过\n' "$BURN_CLI_VER"
        fi
    else
        printf '  ② usb_burn_cli  未安装（--skip-burn-cli 或未找到 whl）\n'
    fi
    if [ "$NEED_MAIN" = 0 ] && [ -n "$BURN_CLI_VER" ] && [ "$NEED_BURN" = 0 ]; then
        printf '%s  两份包均已是最新版本，本次未做任何变更。%s\n' "$C_OK" "$C_OFF"
    fi
    say "  两个包均装在同一个 venv：${VENV_PY:-${VENV_DIR}/bin/python}"
    say "  安装环境：Python $CHOSEN_VER"
    if [ "$OFFLINE" = 1 ]; then
        say "  安装方式：离线（--no-index --find-links，无任何网络访问）"
        say "  离线包目录：$OFF_SRC"
    elif [ "$REQ_USED" = 1 ]; then
        say "  安装方式：在线 + requirements.txt 清单"
        say '  依赖清单：scripts/requirements.txt'
    else
        say "  安装方式：在线（pip 自动解析依赖）"
    fi
    say ''

    local cli="${VENV_DIR}/bin/anyka-dev-mcp"
    printf '%s接下来（详见 SKILL.md「安装后必做的四步」）：%s\n' "$C_INFO" "$C_OFF"
    say '  1) 准备 assets 目录（config_uboot_nor.txt / SDK_CPU_DDR2.ini / producer_39xx.bin / env_uboot.img / zerofile）'
    if [ -n "$BURN_CLI_BIN" ]; then
        say '     —— CLI 二进制已由 usb_burn_cli 包提供，无需自行构建 ——'
        say "  2) 配置:  \"$cli\" set --assets-dir <用户指定的assets目录> --cli-path \"$BURN_CLI_BIN\" --serial <枚举后用户选定的串口>"
    else
        say "  2) 配置:  \"$cli\" set --assets-dir <用户指定的assets目录> --cli-path <usb_burn_cli 路径> --serial <枚举后用户选定的串口>"
    fi
    say '     注意：assets 目录须让用户指定（烧录 config 默认取其下 config_uboot_nor.txt）；串口先用 serial.tools.list_ports 枚举本机端口再让用户选，勿照抄占位（见 SKILL.md「第 3 步详解」）'
    say "  3) 启动:  \"$cli\" start    状态:  \"$cli\" status"
    say '  4) 接入 Claude Code: claude mcp add --transport sse scsi-upgrade http://127.0.0.1:8765/sse'
    say '     （stdio 方式无需先 start，见 SKILL.md「接入 Claude Code」方式 B）'
    say ''

    # Linux 专属：一次性权限配置（udev + setcap 为主，sudo 兜底）
    if [ "$SKIP_BURN" = 0 ] && [ -n "$BURN_CLI_BIN" ]; then
        if confirm_permissions "$BURN_CLI_BIN"; then
            say ''
            say "  烧录权限已配置完成。验证（不加 sudo）：\"$BURN_CLI_BIN\" --device-scan"
            say '  # 重装 wheel 会替换二进制、capability 随之丢失——重跑本脚本即可自动补回'
            say ''
        else
            printf '%s首次烧录前需手工配置权限（普通用户即可，勿 sudo 运行工具）：%s\n' "$C_INFO" "$C_OFF"
            say "  sudo tee $UDEV_RULE_FILE >/dev/null <<'EOF'"
            say '  KERNEL=="sg*", ATTRS{idVendor}=="2c91", MODE="0666"'
            say '  KERNEL=="sg*", ATTRS{idVendor}=="04d6", MODE="0666"'
            say '  SUBSYSTEM=="block", KERNEL=="sd*", ATTRS{idVendor}=="2c91", MODE="0666"'
            say '  SUBSYSTEM=="block", KERNEL=="sd*", ATTRS{idVendor}=="04d6", MODE="0666"'
            say '  EOF'
            say '  sudo udevadm control --reload && sudo udevadm trigger'
            say "  sudo setcap cap_sys_rawio+ep \"$BURN_CLI_BIN\""
            say "  getcap \"$BURN_CLI_BIN\"        # 回显 cap_sys_rawio=ep 即成功"
            say '  # 重装 wheel 后 setcap 需重做（文件被替换，capability 丢失）'
            say ''
            say "  做完先验证（不加 sudo）：\"$BURN_CLI_BIN\" --device-scan"
            say '    能列出设备 = 权限已生效，到此为止。'
            say ''
            say '  若仍报 Permission denied（exit 255），说明 udev/setcap 没生效，改用 sudo 兜底：'
            say "    sudo \"$BURN_CLI_BIN\" --device-scan                    # 手工烧录，命令前加 sudo"
            say "    printf '#!/bin/sh\\nexec sudo -n %s \"\$@\"\\n' \"$BURN_CLI_BIN\" | sudo tee /usr/local/bin/anyka-burn-cli >/dev/null"
            say '    sudo chmod 755 /usr/local/bin/anyka-burn-cli           # 经 MCP 烧录必须用 wrapper'
            say "    printf '%s ALL=(root) NOPASSWD: %s\\n' \"\$USER\" \"$BURN_CLI_BIN\" | sudo tee /etc/sudoers.d/anyka-burn >/dev/null"
            say '    sudo chmod 440 /etc/sudoers.d/anyka-burn && sudo visudo -c'
            say '    sudo -n /usr/local/bin/anyka-burn-cli --version        # 能打印版本 = 链路通'
            say "    \"$cli\" set --cli-path /usr/local/bin/anyka-burn-cli ...   # cli-path 改指 wrapper"
            say ''
            say '  兜底注意：wrapper 必须用 sudo -n（非交互），否则会在服务里等密码、表现成“烧录卡住”；'
            say '        sudoers 文件名不能带“.”；只 sudo 烧录 CLI 这一层，安装/启停仍用普通用户。'
            say ''
        fi
    fi
    say "venv 命令目录: ${VENV_DIR}/bin"
    say "（未加入 PATH 时用绝对路径，或：export PATH=\"${VENV_DIR}/bin:\$PATH\"）"
}

# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
main() {
    parse_args "$@"
    trap cleanup EXIT

    detect_py3 || \
        warn '未找到可用的 python：解压 zip / 校验 sha256 的兜底路径不可用（若有 unzip + sha256sum 可忽略）。'

    locate_package
    resolve_whl
    verify_sums "$(dirname -- "$WHL")"

    EXPECTED_VER=""
    local base
    base=$(basename -- "$WHL")
    EXPECTED_VER=$(printf '%s' "$base" | sed -nE 's/^anyka_dev_mcp-([0-9][^-]*)-.*/\1/p')
    if [ -n "$EXPECTED_VER" ]; then info "wheel 版本号: $EXPECTED_VER"; else warn '无法从 wheel 文件名解析版本号，跳过版本比对。'; fi

    if [ "$OFFLINE" = 1 ]; then resolve_offline_source; fi

    pick_python
    ensure_venv

    # ---- 版本比对：① ----
    NEED_MAIN=0; FORCE_MAIN=0
    local installed_main
    installed_main=$(installed_version "$VENV_PY" 'anyka-dev-mcp')
    if [ "$FORCE" = 1 ]; then
        NEED_MAIN=1; info "指定 --force：强制重装 ①（已装 ${installed_main:-未安装}）"
    elif [ -z "$installed_main" ]; then
        NEED_MAIN=1; info "① anyka-dev-mcp：未安装 → 安装 ${EXPECTED_VER:-未知版本}"
    elif printf '%s' "$installed_main" | grep -q ','; then
        NEED_MAIN=1; warn "① anyka-dev-mcp：检测到多版本共存（$installed_main）→ 重装修复"
    elif [ -n "$EXPECTED_VER" ] && [ "$installed_main" != "$EXPECTED_VER" ]; then
        NEED_MAIN=1; info "① anyka-dev-mcp：版本不一致（已装 $installed_main，待装 $EXPECTED_VER）→ 安装"
    else
        info "① anyka-dev-mcp：版本一致（已装 $installed_main = wheel $EXPECTED_VER）→ 跳过安装"
    fi
    if [ "$FORCE" = 1 ] || printf '%s' "$installed_main" | grep -q ','; then FORCE_MAIN=1; fi

    if [ "$NEED_MAIN" = 0 ]; then
        if ! "$VENV_PY" -c 'import anyka_mcp_launcher, uart_log_debug_mcp, importlib.util as u; __import__("uboot_upgrade_fw_mcp" if u.find_spec("uboot_upgrade_fw_mcp") else "scsi_upgrade_mcp")' 2>/dev/null; then
            warn '① 已装同版本但模块 import 失败，改为重装。'
            FORCE_MAIN=1; NEED_MAIN=1
        fi
    fi

    REQ_USED=0
    if [ "$NEED_MAIN" = 0 ]; then
        ok '跳过 ① 安装（已是最新版本，环境可用）'
    else
        pip_install_main
    fi

    install_burn_cli
    self_check
    summary
    exit 0
}

# 允许被 source 做单元测试（只有直接执行时才跑 main）
if [ "${BASH_SOURCE[0]}" = "$0" ]; then
    main "$@"
fi
