#!/usr/bin/env bash
# =============================================================================
# download_offline_packages.sh —— 生成 Anyka MCP 离线安装包（Linux 版）
#
# 用于「目标机完全无网」场景：在**有网的同类机器**上跑一次，产出
# offline_packages/ 目录（主 whl + 全部依赖 wheel + usb_burn_cli whl +
# requirements.txt + OFFLINE_INFO.txt），整个目录拷到目标机再离线安装。
#
# 重要：**离线包不能跨平台复用**。wheel 带平台标签（如 cp311-manylinux_x86_64），
# 所以 Linux 的包必须在 Linux 上生成，Windows 的必须在 Windows 上生成。
# 跨小版本/跨架构时用 --target-python / --target-platform 指定。
#
# 用法：见 --help
# =============================================================================

set -uo pipefail

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)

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

OUT_DIR=""
PYTHON_EXE=""
WITH_PSUTIL=0
SKIP_BURN=0
BURN_CLI_WHEEL=""
REQ_FILE=""
TARGET_PYTHON=""
TARGET_PLATFORM=""
INDEX_URL="${ANYKA_INDEX_URL:-http://172.29.5.180:8681/repository/pypi-proxy2/simple}"
TRUSTED_HOST="${ANYKA_TRUSTED_HOST:-172.29.5.180}"

PY3=""
detect_py3() {
    local c
    for c in python3 python; do
        if "$c" -c 'import sys' >/dev/null 2>&1; then PY3=$c; return 0; fi
    done
    PY3=""; return 1
}

usage() {
    cat <<'EOF'
用法: download_offline_packages.sh [选项]

  -o, --out-dir DIR         离线包输出目录（默认 <本脚本目录>/offline_packages）
      --python PATH         用来执行 pip download 的解释器（默认自动挑 3.10~3.13）
      --with-psutil         额外下载 psutil（推荐 extras）
      --skip-burn-cli       不放入 usb_burn_cli whl
      --burn-cli-wheel FILE 指定 usb_burn_cli 的 whl（默认自动找，含从发布 zip 内提取）
      --requirements-file F requirements.txt 路径（默认用本脚本目录下的）
      --target-python V     目标 Python 小版本，如 3.11（跨机器时必填）
      --target-platform P   目标平台，如 manylinux2014_x86_64（跨机器时必填）
  -i, --index-url URL       pip 索引源（默认内网 29 网段 pypi-proxy2）
      --trusted-host HOST   信任的 host（默认 172.29.5.180）
  -h, --help                显示本帮助
EOF
}

parse_args() {
    while [ $# -gt 0 ]; do
        case "$1" in
            -o|--out-dir)          OUT_DIR="${2:-}"; shift 2 ;;
            --python)              PYTHON_EXE="${2:-}"; shift 2 ;;
            --with-psutil)         WITH_PSUTIL=1; shift ;;
            --skip-burn-cli)       SKIP_BURN=1; shift ;;
            --burn-cli-wheel)      BURN_CLI_WHEEL="${2:-}"; shift 2 ;;
            --requirements-file)   REQ_FILE="${2:-}"; shift 2 ;;
            --target-python)       TARGET_PYTHON="${2:-}"; shift 2 ;;
            --target-platform)     TARGET_PLATFORM="${2:-}"; shift 2 ;;
            -i|--index-url)        INDEX_URL="${2:-}"; shift 2 ;;
            --trusted-host)        TRUSTED_HOST="${2:-}"; shift 2 ;;
            -h|--help)             usage; exit 0 ;;
            *)                     usage >&2; fail "未知参数: $1" ;;
        esac
    done
}

# ---------------------------------------------------------------------------
# Python 版本
# ---------------------------------------------------------------------------
PY_PROBE='import sys;print("{}.{}.{}".format(*sys.version_info[:3]))'

py_version() {
    local exe=$1 out
    [ -x "$exe" ] || return 0
    out=$("$exe" -c "$PY_PROBE" 2>/dev/null) || return 0
    printf '%s' "$out"
}
ver_ge() { [ "$(printf '%s\n%s\n' "$1" "$2" | sort -V | head -n1)" = "$2" ]; }
py_ok()  { local v=$1; [ -n "$v" ] || return 1; ver_ge "$v" "3.10" && ! ver_ge "$v" "3.14"; }

pick_python() {
    local candidates=() c v chosen="" chosen_ver="" found=()
    if [ -n "$PYTHON_EXE" ]; then candidates+=("$PYTHON_EXE"); fi
    for v in 3.13 3.12 3.11 3.10; do
        candidates+=("/usr/bin/python$v" "/usr/local/bin/python$v")
        c=$(command -v "python$v" 2>/dev/null) && candidates+=("$c")
    done
    for c in python3 python; do
        v=$(command -v "$c" 2>/dev/null) && candidates+=("$v")
    done

    local seen=""
    for c in "${candidates[@]}"; do
        [ -n "$c" ] || continue
        case "|$seen|" in *"|$c|"*) continue ;; esac
        seen="$seen|$c"
        [ -x "$c" ] || continue
        v=$(py_version "$c")
        [ -n "$v" ] || continue
        found+=("$v  ->  $c")
        if [ -n "$chosen" ]; then continue; fi
        if py_ok "$v"; then chosen=$c; chosen_ver=$v; else warn "跳过 $c（Python $v 不在 3.10~3.13）"; fi
    done

    if [ -z "$chosen" ]; then
        if [ ${#found[@]} -gt 0 ]; then
            printf '%s本机检测到的 Python：%s\n' "$C_WARN" "$C_OFF" >&2
            for c in "${found[@]}"; do printf '    Python %s\n' "$c" >&2; done
            fail '以上版本均在 3.10~3.13 之外。pip download 出来的 wheel 标签会与目标机不符，请先用 --python 指定 3.10~3.13 的解释器。'
        fi
        fail '本机未找到 3.10~3.13 的 Python。请先安装（本 skill 实测 3.11.9），再用 --python <路径> 指定。'
    fi
    CHOSEN_PY=$chosen; CHOSEN_VER=$chosen_ver
    ok "下载用解释器: $CHOSEN_PY (Python $CHOSEN_VER)"
}

# ---------------------------------------------------------------------------
# 定位主包 / ② whl
# ---------------------------------------------------------------------------
# 临时目录统一登记，退出时自动清理（用法：new_temp prefix && dir=$NEW_TEMP）
TEMP_DIRS=()
NEW_TEMP=""
new_temp() {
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

pick_latest() {
    local dir=$1 pat=$2 f t best="" bestt=0
    for f in "$dir"/$pat; do
        [ -f "$f" ] || continue
        t=$(stat -c %Y "$f" 2>/dev/null || echo 0)
        if [ "$t" -gt "$bestt" ]; then bestt=$t; best=$f; fi
    done
    printf '%s' "$best"
}

extract_member_from_zip() {   # <zip> <成员名前缀> <目标目录> → 输出解出的文件路径
    local zip=$1 prefix=$2 dest=$3 name
    [ -n "$PY3" ] || fail '需要一个可用的 python 才能从 zip 内取 wheel。'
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
    printf '%s/%s' "$dest" "$(basename -- "$name")"
}

# 注意：这两个函数用全局变量回传结果，不要用 $(...) 形式——
# 命令替换会连 info 的日志一起捕获，导致路径被污染。
MAIN_WHL=""
resolve_main_whl() {     # 结果存到 $MAIN_WHL；必要时从发布 zip 提取到 OUT_DIR
    local whl zip
    MAIN_WHL=""
    whl=$(pick_latest "$SCRIPT_DIR" 'anyka_dev_mcp-*.whl')
    if [ -n "$whl" ]; then MAIN_WHL=$whl; return 0; fi

    zip=$(pick_latest "$SCRIPT_DIR" 'anyka-dev-mcp-*.zip')
    [ -n "$zip" ] || zip=$(pick_latest "$(dirname -- "$SCRIPT_DIR")" 'anyka-dev-mcp-*.zip')
    [ -n "$zip" ] || fail '找不到主 whl 或其发布 zip，请把发布包放到 skill 的 scripts 目录。'
    info "从 $(basename -- "$zip") 提取主 whl"
    MAIN_WHL=$(extract_member_from_zip "$zip" 'anyka_dev_mcp-' "$OUT_DIR") || return 1
    [ -n "$MAIN_WHL" ]
}

BURN_WHL=""
resolve_burn_whl() {     # 结果存到 $BURN_WHL
    local c hit zhit stage
    BURN_WHL=""
    local cands=()
    if [ -n "$BURN_CLI_WHEEL" ]; then cands+=("$BURN_CLI_WHEEL"); fi
    cands+=("$SCRIPT_DIR" "$(dirname -- "$SCRIPT_DIR")" "$OUT_DIR")

    for c in "${cands[@]}"; do
        [ -n "$c" ] || continue
        if [ -f "$c" ]; then BURN_WHL=$c; return 0; fi
        [ -d "$c" ] || continue
        hit=$(pick_latest "$c" 'usb_burn_cli-*.whl')
        if [ -n "$hit" ]; then BURN_WHL=$hit; return 0; fi
    done

    for c in "${cands[@]}"; do
        [ -n "$c" ] || continue
        [ -d "$c" ] || continue
        zhit=$(pick_latest "$c" 'usb_burn_cli-*.zip')
        if [ -n "$zhit" ]; then UBC_ZIP=$zhit; break; fi
    done
    if [ -n "${UBC_ZIP:-}" ]; then
        new_temp ubc-whl || return 1
        stage=$NEW_TEMP
        if hit=$(extract_member_from_zip "$UBC_ZIP" 'usb_burn_cli-' "$stage"); then
            info "从发布 zip 取出烧录 CLI wheel: $(basename -- "$UBC_ZIP") -> $(basename -- "$hit")"
            cp -f -- "$hit" "$OUT_DIR"/ && { BURN_WHL="$OUT_DIR/$(basename -- "$hit")"; return 0; }
        fi
        warn "从 $(basename -- "$UBC_ZIP") 取 whl 失败"
    fi
    return 1
}

# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
main() {
    parse_args "$@"
    trap cleanup EXIT
    detect_py3 || warn '未找到可用的 python（不影响：仅在需要从 zip 提取 wheel 或算哈希时用到）。'

    if [ -z "$OUT_DIR" ]; then OUT_DIR="${SCRIPT_DIR}/offline_packages"; fi
    mkdir -p "$OUT_DIR" || fail "无法创建输出目录: $OUT_DIR"
    OUT_DIR=$(cd -- "$OUT_DIR" && pwd)

    if [ -z "$REQ_FILE" ]; then REQ_FILE="${SCRIPT_DIR}/requirements.txt"; fi
    [ -f "$REQ_FILE" ] || fail "找不到 requirements.txt: $REQ_FILE（用 --requirements-file 指定）"

    # 跨平台交叉下载必须同时给 --target-python 和 --target-platform，否则 pip 直接报错
    if { [ -n "$TARGET_PLATFORM" ] && [ -z "$TARGET_PYTHON" ]; } || \
       { [ -z "$TARGET_PLATFORM" ] && [ -n "$TARGET_PYTHON" ]; }; then
        fail '--target-platform 与 --target-python 必须同时给出（pip 的交叉下载要求）'
    fi

    pick_python
    ok "requirements: $REQ_FILE"
    ok "输出目录: $OUT_DIR"

    # 未交叉下载时，提示要装在本机同小版本上
    if [ -z "$TARGET_PLATFORM" ]; then
        info "未指定 --target-platform：按本机（$CHOSEN_VER）下载，**目标机 Python 小版本必须与之一致**"
    fi

    # ---- 1. 下载依赖 ----
    local dl=( -m pip download -r "$REQ_FILE" -d "$OUT_DIR"
               --index-url "$INDEX_URL" --trusted-host "$TRUSTED_HOST"
               --prefer-binary --disable-pip-version-check )
    if [ -n "$TARGET_PLATFORM" ]; then
        dl+=( --platform "$TARGET_PLATFORM" --python-version "$TARGET_PYTHON" --only-binary=:all: )
    fi
    info "pip ${dl[*]}"
    "$CHOSEN_PY" "${dl[@]}" || fail '依赖下载失败。检查 pip 源是否可达，或换 --index-url。'

    if [ "$WITH_PSUTIL" = 1 ]; then
        info '补充下载 psutil（推荐 extras）'
        local pdl=( -m pip download 'psutil>=5.9' -d "$OUT_DIR"
                    --index-url "$INDEX_URL" --trusted-host "$TRUSTED_HOST"
                    --prefer-binary --disable-pip-version-check )
        if [ -n "$TARGET_PLATFORM" ]; then
            pdl+=( --platform "$TARGET_PLATFORM" --python-version "$TARGET_PYTHON" --only-binary=:all: )
        fi
        "$CHOSEN_PY" "${pdl[@]}" >/dev/null 2>&1 || \
            warn 'psutil 下载失败，离线安装时将没有 psutil（不影响主功能）。'
    fi
    ok '依赖已下载'

    # ---- 2. 主 whl + requirements ----
    local whl
    resolve_main_whl || fail '未能取得主 whl。'
    whl=$MAIN_WHL
    [ -n "$whl" ] && [ -f "$whl" ] || fail '未能取得主 whl。'
    if [ "$(cd -- "$(dirname -- "$whl")" && pwd)" != "$OUT_DIR" ]; then
        cp -f -- "$whl" "$OUT_DIR"/ || fail "拷贝主 whl 失败: $whl"
        whl="$OUT_DIR/$(basename -- "$whl")"
    fi
    cp -f -- "$REQ_FILE" "$OUT_DIR"/requirements.txt || warn '复制 requirements.txt 失败（不影响安装）'
    ok "主 whl 已放入: $(basename -- "$whl")"

    # ---- 3. ② usb_burn_cli ----
    local ubc=""
    if [ "$SKIP_BURN" = 1 ]; then
        warn '已指定 --skip-burn-cli：离线包里不会有烧录 CLI。'
    else
        UBC_ZIP=""
        if resolve_burn_whl; then
            ubc=$BURN_WHL
        fi
        if [ -n "$ubc" ]; then
            if [ "$(cd -- "$(dirname -- "$ubc")" && pwd)" != "$OUT_DIR" ]; then
                cp -f -- "$ubc" "$OUT_DIR"/ || warn "拷贝 $(basename -- "$ubc") 失败"
                ubc="$OUT_DIR/$(basename -- "$ubc")"
            fi
            ok "usb_burn_cli whl 已放入: $(basename -- "$ubc")"
        else
            warn '未找到 usb_burn_cli（*.whl 或 *.zip），离线包中将没有烧录 CLI（目标机装完后需自行准备 --cli-path）。'
            warn '  用 --burn-cli-wheel <路径> 指定，或把 usb_burn_cli-*.zip / *.whl 放到 scripts/ 目录。'
        fi
    fi

    # ---- 4. OFFLINE_INFO.txt ----
    local n_files total_kb
    n_files=$(find "$OUT_DIR" -maxdepth 1 -type f ! -name 'OFFLINE_INFO.txt' | wc -l | tr -d ' ')
    total_kb=$(du -sk "$OUT_DIR" 2>/dev/null | awk '{print $1}')
    local total_mb
    total_mb=$(awk -v k="${total_kb:-0}" 'BEGIN{printf "%.1f", k/1024}')

    {
        say 'Anyka 烧录/串口升级 MCP 离线安装包（两份 wheel）'
        say '========================================='
        say "生成时间      : $(date '+%Y-%m-%d %H:%M:%S')"
        say "下载机        : $(uname -srm)"
        say "下载用 Python : $CHOSEN_VER  ($CHOSEN_PY)"
        if [ -n "$TARGET_PYTHON" ]; then
            say "目标 Python   : $TARGET_PYTHON   <-- 目标机必须一致，否则 wheel 标签不匹配"
        else
            say "目标 Python   : $CHOSEN_VER   <-- 目标机必须一致，否则 wheel 标签不匹配"
        fi
        if [ -n "$TARGET_PLATFORM" ]; then
            say "目标平台      : $TARGET_PLATFORM"
        else
            say "目标平台      : $(uname -m)（与下载机相同，本机默认）"
        fi
        say "pip 源        : $INDEX_URL"
        say "文件数        : $n_files"
        say "总大小        : $total_mb MB"
        say ''
        say '本包包含两份 wheel（目标机上装进同一个 venv）：'
        say '  1) anyka_dev_mcp-*.whl   MCP 服务 + 启动器'
        say '  2) usb_burn_cli-*.whl    烧录 CLI（无外部依赖，内置三平台二进制）'
        say ''
        say '目标机（无网）安装：'
        say "  bash install_anyka_dev_mcp.sh --offline --offline-dir $(basename -- "$OUT_DIR")"
        say '或手工（两份都要装，同一个 venv）：'
        say "  <venv>/bin/python -m pip install --no-index --find-links <本目录> $(basename -- "$whl")"
        if [ -n "$ubc" ]; then
            say "  <venv>/bin/python -m pip install --no-index --find-links <本目录> --no-deps $(basename -- "$ubc")"
        else
            say '  <venv>/bin/python -m pip install --no-index --find-links <本目录> --no-deps usb_burn_cli-*.whl'
        fi
        say ''
        say '文件清单：'
        local f
        while IFS= read -r f; do say "  $(basename -- "$f")"; done \
            < <(find "$OUT_DIR" -maxdepth 1 -type f ! -name 'OFFLINE_INFO.txt' | sort)
    } > "$OUT_DIR/OFFLINE_INFO.txt"

    say ''
    ok "离线包已就绪: $OUT_DIR  （$n_files 个文件 / $total_mb MB）"
    say '下一步：整个目录拷到目标机（U 盘/共享盘），然后执行：'
    say "    bash install_anyka_dev_mcp.sh --offline --offline-dir \"$OUT_DIR\""
    exit 0
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
    main "$@"
fi
