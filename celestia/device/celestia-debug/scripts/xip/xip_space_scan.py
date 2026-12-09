#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""130c XIP(remap) 空间扫描 —— 纯静态、零依赖、离线可用。

把「XIP 分区空间」的三层口径一次性算出来并做一致性校验:
  A. DDR 预留池    dtsi 的 XIP_MEMORY_*(app 池) / K_XIP_MEMORY_*(内核池)
  B. 换页工作集    内核 post_load swap range(aos.map 符号) / app text(ELF preamble)
  C. Flash 分区     env cfg 的 mtdparts + 镜像实际尺寸

用法:
    python3 xip_space_scan.py                     # cwd 向上找工程根
    python3 xip_space_scan.py --root ~/ak39av130/sky130c
    python3 xip_space_scan.py --json out.json     # 附带机器可读输出
    python3 xip_space_scan.py --dtsi sky_ak3918av130_16m.dtsi   # 只分析指定变体

输出全部为 stdout; 有 FAIL 项时退出码 1。
所有结论都标了数据来源(文件:行), 便于人工复核 —— 不要凭本脚本的输出改配置,
先按 SKILL.md 的判读规则确认, 再让用户拍板。
"""
import argparse
import copy
import json
import os
import re
import struct
import sys

PAGE = 4096

# ---------------------------------------------------------------- 基础工具


def k(n):
    return "%d KB" % (n // 1024)


def pgs(n):
    return "%d 页" % (n // PAGE) if n % PAGE == 0 else "%d B(非整页)" % n


def read(path):
    with open(path, "r", errors="replace") as f:
        return f.read()


class Findings:
    def __init__(self):
        self.items = []

    def add(self, level, scope, msg):
        self.items.append({"level": level, "scope": scope, "msg": msg})

    def fail(self, scope, msg):
        self.add("FAIL", scope, msg)

    def warn(self, scope, msg):
        self.add("WARN", scope, msg)

    def info(self, scope, msg):
        self.add("INFO", scope, msg)

    def dump(self):
        if not self.items:
            return "  (无)"
        order = {"FAIL": 0, "WARN": 1, "INFO": 2}
        out = []
        for it in sorted(self.items, key=lambda x: order[x["level"]]):
            out.append("  [%s] %-22s %s" % (it["level"], it["scope"], it["msg"]))
        return "\n".join(out)

    def has_fail(self):
        return any(i["level"] == "FAIL" for i in self.items)


def find_root(start):
    """从 cwd 向上找工程根。只在"当前目录及其祖先"里找, 找到即停 ——
    绝不去兄弟目录/父工程的其它子目录翻源码(比如在 sdk/ 里跑不能跑去
    sky130c/ 开发树)。SDK 缺什么就如实报缺。"""
    d = os.path.abspath(start)
    while d != "/":
        if detect_layout(d):
            return d
        d = os.path.dirname(d)
    return None


def candidates_near(start, limit=6):
    """找不到根时, 列出邻近可用的工程根, 帮用户选, 不自动跳过去。"""
    base = os.path.abspath(start)
    found = []
    # 先看当前目录下的子目录(例如在 sdk 的上级跑)
    try:
        for n in sorted(os.listdir(base))[:200]:
            p = os.path.join(base, n)
            if os.path.isdir(p) and detect_layout(p):
                found.append(p)
    except OSError:
        pass
    # 再看祖先目录
    d = base
    while d != "/" and len(found) < limit:
        if detect_layout(d) and d not in found:
            found.append(d)
        d = os.path.dirname(d)
    return found[:limit]


# 两种工程布局:
#   dev    : <root>/workbench/{config.mk,chips/<chip>/{dts,configs/{env,burntool}},
#             workspace/{image,os/dtc},scripts}   ← 开发树 sky130c/sky130c2/sky130c3
#   sdk    : <root>/{config.mk,configs,image,os/dtc,scripts,tools/{envtool,burntool},rootfs}
#             ← 交付给客户的预编译 SDK(gw_ws75_2/sdk),无 workbench、无 bengine 源码
def detect_layout(root):
    if os.path.isfile(os.path.join(root, "workbench", "config.mk")):
        return "dev"
    if (os.path.isfile(os.path.join(root, "config.mk"))
            and os.path.isdir(os.path.join(root, "image"))
            and os.path.isdir(os.path.join(root, "os"))):
        return "sdk"
    return None


def layout_paths(root, layout, cfg=None):
    cfg = cfg or {}
    chip = cfg.get("CONFIG_CHIP_SERIES", "AK3918AV130")
    if layout == "dev":
        wb = os.path.join(root, "workbench")
        return {
            "config_mk": os.path.join(wb, "config.mk"),
            "image": os.path.join(wb, "workspace", "image"),
            "dts": os.path.join(wb, "chips", chip, "dts"),
            "env": os.path.join(wb, "chips", chip, "configs", "env"),
            "burntool": os.path.join(wb, "chips", chip, "configs", "burntool"),
            "dtc": os.path.join(wb, "workspace", "os", "dtc", "dtc"),
            "kernel_src": root,
        }
    img = os.path.join(root, "image")
    return {
        "config_mk": os.path.join(root, "config.mk"),
        "image": img,
        # SDK 里板级 dtsi 直接落在 os/dtc/dts(已 prepare 进 workspace 的那份)
        "dts": os.path.join(root, "os", "dtc", "dts"),
        "env": os.path.join(root, "tools", "envtool"),
        "burntool": os.path.join(root, "tools", "burntool"),
        "dtc": os.path.join(root, "os", "dtc", "dtc"),
        # SDK 无 bengine 源码; aos.map/elf 在 image 与 tools/burntool 各一份
        "kernel_src": None,
    }


# ---------------------------------------------------------------- config.mk

def parse_config_mk(path):
    if not os.path.isfile(path):
        return {}
    cfg = {}
    for line in read(path).splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        cfg[key.strip()] = val.strip()
    return cfg


# ---------------------------------------------------------------- dtsi 解析

IDENT = re.compile(r"^[A-Za-z_]\w*$")


def eval_expr(expr, defs):
    """只支持 0x/十进制常量、+ - ( ) 与已定义宏名。"""
    expr = expr.strip().rstrip(";").strip()
    # 去掉注释
    expr = re.sub(r"/\*.*?\*/", "", expr).strip()

    def sub(m):
        name = m.group(0)
        if name in defs:
            return "(%d)" % defs[name]
        raise KeyError(name)

    try:
        return int(expr, 16) if re.fullmatch(r"0[xX][0-9A-Fa-f]+", expr) else int(expr, 10)
    except ValueError:
        pass
    # 替换宏名(最长优先, 避免 SIZE 吃掉 BASE_SIZE)
    for name in sorted(defs, key=len, reverse=True):
        expr = re.sub(r"(?<![A-Za-z0-9_])%s(?![A-Za-z0-9_])" % re.escape(name),
                      "(%d)" % defs[name], expr)
    # 把算式里的十六进制常量转十进制(此前只有"整串是单个常量"时才会走上面那条捷径)
    expr = re.sub(r"0[xX]([0-9A-Fa-f]+)", lambda m: str(int(m.group(1), 16)), expr)
    return _arith(expr)


class _Arith(object):
    """极简递归下降求值: 只认 十进制整数、+ - ( )。不用 eval。
    输入在调用前已被替换为纯数字算式, 这里再校验一次字符集。"""

    def __init__(self, text):
        self.s = text
        self.i = 0

    def parse(self):
        if not re.fullmatch(r"[0-9+\-() \t]*", self.s):
            raise ValueError("非法字符: %r" % self.s)
        v = self._expr()
        self._skip()
        if self.i != len(self.s):
            raise ValueError("多余字符: %r" % self.s[self.i:])
        return v

    def _skip(self):
        while self.i < len(self.s) and self.s[self.i] in " \t":
            self.i += 1

    def _expr(self):
        """expr := term (('+'|'-') term)* —— 一元负号在 term 处理"""
        v = self._term()
        while True:
            self._skip()
            if self.i < len(self.s) and self.s[self.i] in "+-":
                op = self.s[self.i]
                self.i += 1
                r = self._term()
                v = v + r if op == "+" else v - r
            else:
                return v

    def _term(self):
        self._skip()
        if self.i < len(self.s) and self.s[self.i] == "-":
            self.i += 1
            return -self._term()
        if self.i < len(self.s) and self.s[self.i] == "+":
            self.i += 1
            return self._term()
        if self.i < len(self.s) and self.s[self.i] == "(":
            self.i += 1
            v = self._expr()
            self._skip()
            if self.i >= len(self.s) or self.s[self.i] != ")":
                raise ValueError("括号不匹配: %r" % self.s)
            self.i += 1
            return v
        start = self.i
        while self.i < len(self.s) and self.s[self.i].isdigit():
            self.i += 1
        if start == self.i:
            raise ValueError("缺少数字: %r" % self.s)
        return int(self.s[start:self.i])


def _arith(text):
    return _Arith(text).parse()


def parse_dtsi(path):
    """返回 dict: defines / memory(ddr_base,size) / nodes[{name,compat,base,size,status,line}]"""
    text = read(path)
    lines = text.splitlines()
    body = "\n".join(re.sub(r"/\*.*?\*/", "", ln, flags=re.S) for ln in lines)
    defs = {}
    for i, ln in enumerate(lines, 1):
        m = re.match(r"\s*#define\s+([A-Za-z_]\w*)\s+(.+)$", ln.split("//")[0].split("/*")[0])
        if not m:
            continue
        name, expr = m.group(1), m.group(2)
        try:
            defs[name] = eval_expr(expr, defs)
        except Exception:
            pass

    out = {"path": path, "defines": defs, "memory": None, "nodes": []}

    m = re.search(r"memory\s*\{(.*?)\}", body, re.S)
    if m:
        rm = re.search(r"reg\s*=\s*<\s*([^>\s]+)\s+([^>\s]+)\s*>", m.group(1))
        if rm:
            try:
                out["memory"] = (eval_expr(rm.group(1), defs), eval_expr(rm.group(2), defs))
            except Exception:
                pass

    # reserved-memory 子节点: name: name@addr { ... }
    for nm in re.finditer(r"([A-Za-z_]\w*)\s*:\s*[A-Za-z_]\w*@[0-9A-Fa-f]+\s*\{(.*?)\n\s*\};",
                          body, re.S):
        name, blk = nm.group(1), nm.group(2)
        if "reg" not in blk and "size" not in blk:
            continue
        base = size = None
        cm = re.search(r'compatible\s*=\s*"([^"]+)"', blk)
        rm = re.search(r"\breg\s*=\s*<\s*([^>\s]+)\s+([^>\s]+)\s*>", blk)
        if rm:
            try:
                base = eval_expr(rm.group(1), defs)
                size = eval_expr(rm.group(2), defs)
            except Exception:
                pass
        else:  # dma_reserved 用 size=<X> 且无 reg 的变体: 仅 size 可知
            sm = re.search(r"\bsize\s*=\s*<\s*([^>\s]+)\s*>", blk)
            if sm:
                try:
                    size = eval_expr(sm.group(1), defs)
                except Exception:
                    pass
        sm = re.search(r'status\s*=\s*"([^"]+)"', blk)
        status = sm.group(1) if sm else "okay"
        out["nodes"].append({
            "name": name,
            "compat": cm.group(1) if cm else None,
            "base": base,
            "size": size,
            "status": status,
        })
    return out


def pool_define_pair(dtsi, base_name, size_name):
    d = dtsi["defines"]
    if base_name in d and size_name in d:
        return d[base_name], d[size_name]
    return None, None


# ---------------------------------------------------------------- 内核 map

MAP_SYMS = [
    "__text_start", "__post_load_start", "__post_text_start", "__post_rodata_start",
    "__post_rodata_end", "__post_data_start", "__post_load_end",
    "__post_pinned_text_start", "__post_pinned_text_end",
    "__post_pinned_rodata_start", "__post_pinned_rodata_end",
    "__bss_start_all", "_heap_end", "__bss_end",
]


def parse_map(path):
    syms = {}
    if not os.path.isfile(path):
        return None
    sym_re = re.compile(r"^\s+0x([0-9A-Fa-f]{16})\s+(\w+)\s*=")
    pat = re.compile(r"^\s+0x([0-9A-Fa-f]{16})\s+(%s)\b" % "|".join(MAP_SYMS))
    with open(path, "r", errors="replace") as f:
        for line in f:
            m = pat.match(line)
            if m:
                syms.setdefault(m.group(2), int(m.group(1), 16))
    return syms or None


def kernel_space(syms):
    if not syms or "__post_load_start" not in syms or "__post_data_start" not in syms:
        return None
    ps = syms["__post_load_start"]
    pd = syms["__post_data_start"]
    r = {
        "start": ps,
        "end": pd,
        "swap_bytes": pd - ps,
        "swap_pages": (pd - ps + PAGE - 1) // PAGE,
    }
    keep = ["__post_text_start", "__post_rodata_start", "__post_rodata_end",
            "__post_pinned_text_start", "__post_pinned_text_end",
            "__post_pinned_rodata_start", "__post_pinned_rodata_end"]
    if all(s in syms for s in keep):
        r["post_text"] = syms["__post_rodata_start"] - syms["__post_text_start"]
        r["post_rodata"] = syms["__post_rodata_end"] - syms["__post_rodata_start"]
        r["pinned_text"] = syms["__post_pinned_text_end"] - syms["__post_pinned_text_start"]
        r["pinned_rodata"] = syms["__post_pinned_rodata_end"] - syms["__post_pinned_rodata_start"]
        r["pinned_bytes"] = r["pinned_text"] + r["pinned_rodata"]
        r["pinned_pages"] = (r["pinned_bytes"] + PAGE - 1) // PAGE
    for name in ("__text_start", "_heap_end", "__bss_end"):
        if name in syms:
            r[name] = syms[name]
    return r


# ---------------------------------------------------------------- app ELF

PREAMBLE_MAGIC = 0xFEE16666


def parse_app_elf(path):
    """读 ELF 里 .preamble (magic=0xfee16666) 的 text/data/zero 边界。
    preamble_t 前 10 个字: magic, app_name, text_start, text_end,
    data_start, data_end, zero_start, zero_end, dyn_start, dyn_end。"""
    if not os.path.isfile(path):
        return None
    d = open(path, "rb").read()
    if d[:4] != b"\x7fELF":
        return None
    is64 = d[4] == 2
    end = "<" if d[5] == 1 else ">"
    try:
        if is64:
            phoff, = struct.unpack_from(end + "Q", d, 32)
            phentsize, phnum = struct.unpack_from(end + "HH", d, 54)
        else:
            phoff, = struct.unpack_from(end + "I", d, 28)
            phentsize, phnum = struct.unpack_from(end + "HH", d, 42)
    except struct.error:
        return None
    # 逐个 PT_LOAD 找 preamble
    for i in range(phnum):
        o = phoff + i * phentsize
        if is64:
            p_type, = struct.unpack_from(end + "I", d, o)
            p_offset, p_vaddr, _, p_filesz = struct.unpack_from(end + "QQQQ", d, o + 8)[:4]
        else:
            p_type, p_offset, p_vaddr, _, p_filesz = struct.unpack_from(end + "IIIII", d, o)
        if p_type != 1 or p_filesz < 40:
            continue
        magic, = struct.unpack_from(end + "I", d, p_offset)
        if magic != PREAMBLE_MAGIC:
            continue
        words = struct.unpack_from(end + "10I", d, p_offset)
        return {
            "path": path,
            "magic": words[0],
            "text_start": words[2], "text_end": words[3],
            "data_start": words[4], "data_end": words[5],
            "zero_start": words[6], "zero_end": words[7],
            "text_bytes": words[3] - words[2],
            "text_pages": (words[3] - words[2] + PAGE - 1) // PAGE,
            "data_bytes": words[5] - words[4],
            "bss_bytes": words[7] - words[6],
            "file_bytes": os.path.getsize(path),
        }
    return None


# ---------------------------------------------------------------- flash 分区

MTDPARTS_RE = re.compile(r"mtdparts=([^\"\s]+)")
PART_RE = re.compile(r"(\d+)K@0x([0-9A-Fa-f]+)\((\w+)\)")


def parse_env_cfg(path):
    txt = read(path)
    m = MTDPARTS_RE.search(txt)
    if not m:
        return None
    spec = m.group(1)
    # 去掉控制器前缀 spi-nor: / spi0.0:
    if ":" in spec.split("@")[0]:
        spec = spec.split(":", 1)[1]
    parts = []
    for p in spec.split(","):
        pm = PART_RE.search(p)
        if not pm:
            continue
        parts.append({
            "name": pm.group(3),
            "size": int(pm.group(1)) * 1024,
            "off": int(pm.group(2), 16),
        })
    return {"path": path, "parts": parts, "raw": spec}


DOWNLOAD_RE = re.compile(
    r"download_to_nand\w*\s*=\s*([\w.\-]+)\s*,\s*(\w+)\s*,\s*(0x[0-9A-Fa-f]+)\s*,\s*(0x[0-9A-Fa-f]+)")


def parse_burntool_txt(path):
    """burntool txt 是 UTF-16LE。返回 {(img, part): (off, size)} —— 这是真正烧录的内容与落点。"""
    if not os.path.isfile(path):
        return None
    raw = open(path, "rb").read()
    txt = None
    for enc in ("utf-16-le", "utf-16", "utf-8"):
        try:
            txt = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if txt is None:
        return None
    entries = {}
    for m in DOWNLOAD_RE.finditer(txt):
        entries[(m.group(1), m.group(2))] = (int(m.group(3), 16), int(m.group(4), 16))
    return entries or None


ROW_RE = re.compile(
    r"^\[(\d+)\].*?\|\s*(kern|app)\s*\|"
    r"\s*(\d+)\s*\|\s*(\d+)\s*\|\s*(\d+)\s*\|\s*(\d+)\s*\|\s*(\d+)\s*"
    r"\|\s*(\d+)\s*\|\s*(\d+)\s*\|\s*(\d+)\s*\|\s*(\d+)\s*\|?\s*$")


def parse_xip_log(path):
    """解析 xip_stat 输出(remap_pool_disp 表格), 返回逐池采样。
    字段: total used pin hot free swap_in evict eval_rld eval (后两个是累计值)。
    xip_stat 每行是独立时刻, kern/app 两行同 ts。"""
    samples = []
    cur = None
    with open(path, "r", errors="replace") as f:
        for line in f:
            m = ROW_RE.match(line.strip())
            if not m:
                continue
            ts, pool = int(m.group(1)), m.group(2)
            vals = [int(m.group(i)) for i in range(3, 12)]
            keys = ("total", "used", "pin", "hot", "free", "swap_in", "evict", "eval_rld", "eval")
            rec = dict(zip(keys, vals))
            if cur is None or cur["ts"] != ts:
                cur = {"ts": ts, "kern": None, "app": None}
                samples.append(cur)
            cur[pool] = rec
    return samples


def log_summary(samples):
    """按相邻采样求速率(次/秒), 返回 {pool: {...}}。"""
    out = {}
    if len(samples) < 2:
        return out
    first = samples[0]
    last = samples[-1]
    dt = (last["ts"] - first["ts"]) / 1000.0
    for pool in ("kern", "app"):
        a, b = first.get(pool), last.get(pool)
        if not a or not b or dt <= 0:
            continue
        d_swap = b["swap_in"] - a["swap_in"]
        d_ev = b["evict"] - a["evict"]
        out[pool] = {
            "samples": sum(1 for s in samples if s.get(pool)),
            "span_s": dt,
            "total_pages": b["total"],
            "used": b["used"], "pin": b["pin"], "hot": b["hot"], "free": b["free"],
            "swap_in": d_swap, "evict": d_ev,
            "swap_in_per_s": d_swap / dt, "evict_per_s": d_ev / dt,
            # 每次换入几乎都伴随驱逐 → 池饱和且无有效命中
            "evict_ratio": (d_ev / d_swap) if d_swap else 0.0,
            # hot 占总槽比: 高说明 LFU 在起作用, 低且 evict 高说明抖动
            "hot_ratio": (b["hot"] / b["total"]) if b["total"] else 0.0,
        }
    return out


# 基线 reserved-memory 节点(开发工程 sky_ak3918av130*.dtsi 都有)。
# 不在这个集合里的 = 客户/项目自定义添加的节点 —— 结论要标明"非基线",
# 不能把客户的自定义布局当成我们的规范来评价。
BASELINE_NODES = {"dma_reserved", "xip_reserved", "k_xip_reserved", "minisys_reserved"}
BASELINE_COMPATS = {"anyka,xip-pool", "anyka,k-xip-pool"}


def is_baseline_node(nd):
    if nd.get("compat") in BASELINE_COMPATS:
        return True
    return nd.get("name") in BASELINE_NODES


# ---------------------------------------------------------------- dtb 选择

def dtsi_from_dtb_name(dtb_name):
    """dtb 名 → 对应的 sky_ak3918av130*.dtsi。两套命名只共享容量后缀:
         EVB_CBDM_..._16m_1mp.dtb      → sky_ak3918av130_16m_1mp.dtsi
         EVB_CBDM_..._32m.dtb          → sky_ak3918av130_32m.dtsi
         *_16m_one_i2c_dual.dtb        → sky_ak3918av130_16m.dtsi
         其余(无容量后缀)               → sky_ak3918av130.dtsi
    """
    n = dtb_name.lower()
    if "_16m_1mp" in n or "_1mp" in n:
        return "sky_ak3918av130_16m_1mp.dtsi"
    if "_32m" in n:
        return "sky_ak3918av130_32m.dtsi"
    if "_16m" in n:
        return "sky_ak3918av130_16m.dtsi"
    return "sky_ak3918av130.dtsi"


def burntool_default_dtb(bt_dir, env_rows=None, cap_suffix=None, available=None):
    """burntool 里烧的 dtb, 作为默认值。
    要过三道筛: (1) 只认 config_uboot_* 套件(SPL 套件烧的是 skyOS.dtb);
    (2) 只认当前容量变体(16m/32m); (3) 该 dtb 在 image/ 下真实存在 ——
    32M/通用套件里写的 skyOS.dtb 是构建时重命名的, 不一定有对应文件。"""
    def ok(img):
        low = img.lower()
        if not low.endswith(".dtb"):
            return False
        if cap_suffix and cap_suffix not in low:
            return False
        if available is not None and img not in available:
            return False
        return True

    for e in (env_rows or []):
        for (img, part) in (e.get("burntool") or {}):
            if part == "DTB" and ok(img):
                return img
    if bt_dir and os.path.isdir(bt_dir):
        for x in sorted(os.listdir(bt_dir)):
            if not (x.startswith("config_uboot_") and x.endswith(".txt")):
                continue
            bt = parse_burntool_txt(os.path.join(bt_dir, x))
            for (img, part) in (bt or {}):
                if part == "DTB" and ok(img):
                    return img
    return None


def dtb_pool_summary(dtc, dtb_path):
    """用 dtc 反编译 dtb, 取池 base/size/status, 供选择清单显示。"""
    if not (dtc and os.path.isfile(dtc) and os.path.isfile(dtb_path)):
        return None
    import subprocess
    try:
        txt = subprocess.run([dtc, "-I", "dtb", "-O", "dts", dtb_path], shell=False,
                             capture_output=True, text=True, timeout=30).stdout
    except Exception:
        return None
    out = {}
    for m in re.finditer(r'compatible\s*=\s*"(anyka,(?:k-)?xip-pool)"(.*?)(?=\n\s*\};)', txt, re.S):
        compat, blk = m.group(1), m.group(2)
        rm = re.search(r"reg\s*=\s*<\s*0x([0-9A-Fa-f]+)\s+0x([0-9A-Fa-f]+)\s*>", blk)
        st = re.search(r'status\s*=\s*"(\w+)"', blk)
        if rm:
            out[compat] = (int(rm.group(2), 16), (st.group(1) if st else "okay"))
    return out


def check_stale_comments(dtsi_path, defs):
    """检测 dtsi 里与宏值不符的注释 —— 改池后最容易忘记同步的地方。
    两类: (a) /* N x 4KB slots */ 里的 N; (b) 文件头的布局图(XIP 0x… +0x…)。
    返回告警文案列表。"""
    out = []
    lines = read(dtsi_path).splitlines()
    for i, ln in enumerate(lines, 1):
        m = re.match(r"\s*#define\s+(XIP_MEMORY_SIZE|K_XIP_MEMORY_SIZE)\s+(0x[0-9A-Fa-f]+)", ln)
        if not m:
            continue
        mac, val = m.group(1), int(m.group(2), 16)
        cm = re.search(r"(\d+)\s*x\s*4KB\s*slots", ln)
        if cm and int(cm.group(1)) != val // PAGE:
            out.append("第 %d 行注释写 %s 页, 实际 %d 页 —— 注释过期" % (i, cm.group(1), val // PAGE))
        # 文件头布局图: XIP 0x… +0x…(…KB)
        tag = "XIP" if mac == "XIP_MEMORY_SIZE" else "K_XIP"
        for j, hl in enumerate(lines[:60], 1):
            hm = re.search(r"\b%s\s+0x[0-9A-Fa-f]+\s*\+0x([0-9A-Fa-f]+)" % tag, hl)
            if hm and int(hm.group(1), 16) != val:
                out.append("第 %d 行布局图写 %s +0x%X, 实际 0x%X —— 布局图过期"
                           % (j, tag, int(hm.group(1), 16), val))
                break
    return out

def list_sources(image_dir, dtc, f, bt_dir=None, cfg=None, dts_dir=None, quiet=False):
    """列出可选的分析对象。
    主线是 dts —— 改配置改的是 dts, dtb 只是它的编译产物;
    所以 dts 清单在前且是主选, dtb 仅作为"已编译产物"附带显示(用于 --verify 交叉核对)。
    返回 (dtb_entries, bt_state)。"""
    cfg = cfg or {}
    dtbs = []
    if image_dir and os.path.isdir(image_dir):
        dtbs = sorted(x for x in os.listdir(image_dir) if x.lower().endswith(".dtb"))

    # ---- 主清单: dts
    dts_entries = list_dts_files(image_dir, dts_dir, f, quiet=quiet)

    # ---- 附: dtb 产物(供 --verify / --dtb 使用, 不是主选路径)
    if dtbs and not quiet:
        cap_suffix = "16m" if cfg.get("CONFIG_DDR_16M") == "y" else "32m" if cfg.get("CONFIG_DDR_32M") == "y" else None
        default = burntool_default_dtb(bt_dir, cap_suffix=cap_suffix, available=set(dtbs))
        print("\n--- 0.2 已编译产物 image/*.dtb(%d 份, 仅供 --verify 交叉核对) ---" % len(dtbs))
        print("      (分析入口是上面的 dts; dtb 只是 dts 编出来的结果)")
        built_names = {os.path.basename(e[1])[:-4] for e in dts_entries} if dts_entries else set()
        lines = []
        for x in dtbs:
            info = dtb_pool_summary(dtc, os.path.join(image_dir, x))
            app = info.get("anyka,xip-pool") if info else None
            krn = info.get("anyka,k-xip-pool") if info else None
            a_s = "%5dK" % (app[0] // 1024) if app else "    -"
            k_s = "%5dK" % (krn[0] // 1024) if krn else "    -"
            mark = " ← burntool 当前烧录" if x == default else ""
            if built_names and x[:-4] not in built_names:
                mark += "  [无同名 dts]"
            lines.append("   %-58s app %s  kern %s%s" % (x, a_s, k_s, mark))
        for ln in lines:
            print(ln)
    else:
        f.warn("dtb", "image/ 下没有 dtb(未编译?); 分析可只依据 dts")

    bt_state = list_burntool_txts(bt_dir, f, burntool_default_dtb(bt_dir, available=set(dtbs)),
                                     quiet=quiet)
    if isinstance(bt_state, dict):
        bt_state["dts"] = dts_entries
    return [(os.path.join(image_dir, x), x) for x in dtbs], bt_state


def dtsi_from_board_dts(dts_path, dts_dir):
    """板级 .dts 是 EVB_CBDM_xxx.dts, #include 了 EVB_CBDM_xxx.dtsi,
    后者再 #include sky_ak3918av130_16m.dtsi 这类真正的布局文件。
    顺着 include 链找到 sky_ak3918av130*.dtsi —— 那才是内存布局的源。"""
    if not dts_path or not os.path.isfile(dts_path):
        return None
    seen = set()
    frontier = [dts_path]
    while frontier:
        cur = frontier.pop(0)
        if cur in seen or not os.path.isfile(cur):
            continue
        seen.add(cur)
        for m in re.finditer(r'#include\s+"([^"]+)"', read(cur)):
            inc = os.path.basename(m.group(1))
            if re.match(r"sky_ak3918av130.*\.dtsi$", inc):
                return inc
            frontier.append(os.path.join(dts_dir, inc))
    return None

def list_dts_files(image_dir, dts_dir, f, quiet=False):
    """列出 os/dtc/dts 下的 .dts 源文件, 并标注是否有同名 dtb(是否已编译)。
    返回 [(dts_path, name, has_dtb)], 供 --dts 选择。"""
    if not dts_dir or not os.path.isdir(dts_dir):
        return []
    dts = sorted(x for x in os.listdir(dts_dir) if x.endswith(".dts"))
    if not dts:
        return
    built = set()
    if image_dir and os.path.isdir(image_dir):
        built = {x[:-4] for x in os.listdir(image_dir) if x.endswith(".dtb")}
    if quiet:
        # 已用 --dts 指定, 不再铺满整屏; 只给一行摘要
        return [(os.path.join(dts_dir, x), x, x[:-4] in built) for x in dts]
    print("\n--- 0. 可选 dts 源(%d 份, 目录 %s)  ← 分析入口" % (len(dts), dts_dir))
    ready = [x for x in dts if x[:-4] in built]
    unbuilt = [x for x in dts if x[:-4] not in built]
    for x in ready:
        print("   ✓ %s  (已编译, 同名 dtb 存在)" % x)
    for x in unbuilt:
        print("   · %s  (未编译, image/ 下无同名 dtb)" % x)
    print("\n   分析对象是 dts 表达的内存布局(dtb 由 dts 编译而来, 只用于交叉核对)。")
    print("   用法: --dts <编号|文件名>  例如 --dts 3")
    return [(os.path.join(dts_dir, x), x, x[:-4] in built) for x in dts]


def list_burntool_txts(bt_dir, f, default_dtb=None, quiet=False):
    """列出 config_*.txt 烧录套件, 标注各自烧哪份 dtb、分区表套件。
    这是烧录工具真正读取的配置, 与 env cfg 构成双源。"""
    if not bt_dir or not os.path.isdir(bt_dir):
        return {}
    txts = sorted(x for x in os.listdir(bt_dir) if x.startswith("config_") and x.endswith(".txt"))
    if not txts:
        return {}
    rows = []
    default_bt = None
    for x in txts:
        bt = parse_burntool_txt(os.path.join(bt_dir, x)) or {}
        dtb = next((img for (img, part) in bt if part == "DTB"), None)
        parts = sorted({p for (_, p) in bt})
        rows.append((x, dtb, parts))
        if dtb and default_dtb and dtb == default_dtb:
            default_bt = x
    if quiet:
        return {"entries": rows, "default": default_bt}
    print("\n--- 0.3 烧录配置清单 config_*.txt(%d 份, 目录 %s) ---" % (len(txts), bt_dir))
    print("   #  配置文件                                                 烧录的 dtb                                    分区")
    print("  " + "-" * 118)
    for i, (x, dtb, parts) in enumerate(rows, 1):
        mark = " ← 与当前 dtb 匹配" if x == default_bt else ""
        # 是否含 XIP 关心的分区
        key = "/".join(p for p in parts if p in ("UBOOT", "DTB", "KERNEL", "ROOTFS", "CONFIG", "MINISYS"))
        print("  %2d) %-58s %-44s %s%s" % (i, x, dtb or "-", key, mark))
    print("\n  烧录工具按所选 config_*.txt 落盘; 其中的 download_to_nand* 才是真实落点与长度。")
    print("  用法: --bt <编号|文件名> 指定要校验的烧录套件(默认取与选中 dtb 匹配的那份)")
    return {"entries": rows, "default": default_bt}


def parse_dtb_sel(sel, entries):
    """解析 '5,12' / 'EVB_xxx.dtb' / 'all' → [(path,name)]"""
    if not sel:
        return []
    sel = sel.strip()
    if sel.lower() == "all":
        return entries
    picked = []
    by_name = {n: (p, n) for p, n in entries}
    for tok in re.split(r"[,; ]+", sel):
        if not tok:
            continue
        if tok.isdigit():
            i = int(tok)
            if 1 <= i <= len(entries):
                picked.append(entries[i - 1])
            else:
                picked = picked
        elif tok in by_name:
            picked.append(by_name[tok])
        else:
            # 允许省略 .dtb 或只给前缀
            hits = [e for e in entries if e[1].startswith(tok) or e[1] == tok + ".dtb"]
            if len(hits) == 1:
                picked.append(hits[0])
    return picked


def render_layout(regions, fdt_addr, mem, ks, app, ddr_bytes):
    """输出完整 DDR 内存布局图(从低到高), 标出 XIP 池、DMA、DTB、minisys、
    内核静态段、以及 uboot 传入的 DTB 地址落点。"""
    rows = []
    # 内核静态区(pre_load + post_data + bss + 静态堆): 从 DDR base 到 _heap_end
    if ks and "_heap_end" in ks and mem:
        rows.append({"name": "kernel 静态(bss+heap)", "base": mem[0],
                     "end": ks["_heap_end"], "kind": "kernel"})
    for r in regions:
        rows.append({"name": r["name"], "base": r["base"], "end": r["base"] + r["size"],
                     "kind": "reserved", "status": r["status"],
                     "compat": r.get("compat"), "baseline": r.get("baseline", True)})
    rows = [r for r in rows if r["end"] > r["base"]]
    rows.sort(key=lambda r: r["base"])

    total = mem[1] if mem else None
    top = mem[0] + mem[1] if mem else max(r["end"] for r in rows) if rows else 0
    print("\n--- E. DDR 内存布局 (0x%08X → 0x%08X, %s) ---" % (mem[0] if mem else 0, top, k(total) if total else "?"))
    print("   %-10s %-34s %-10s %s" % ("地址", "区间", "大小", "用途"))
    print("   " + "-" * 82)
    cur = mem[0] if mem else rows[0]["base"] if rows else 0
    for r in rows:
        if r["base"] > cur:
            print("   0x%08X %-34s %-10s %s" % (cur, "空闲 / k_phymm 动态池",
                                              k(r["base"] - cur), "(内核/应用动态分配)"))
        mark = ""
        c = r.get("compat") or ""
        if "xip-pool" in c and "k-" in c:
            mark = "← 内核 XIP 池"
        elif "xip-pool" in c:
            mark = "← app XIP 池"
        elif r["kind"] == "kernel":
            mark = "内核镜像常驻"
        elif "dma" in r["name"]:
            mark = "ion DMA"
        elif "dtb" in r["name"]:
            mark = "DTB 预留" + ("" if r.get("baseline", True) else " ★非基线(客户自定义)")
        elif "minisys" in r["name"]:
            mark = "从核"
        st = "" if r.get("status", "okay") == "okay" else "  [disabled]"
        print("   0x%08X %-34s %-10s %s%s" % (r["base"],
                                             "%s..0x%08X" % (r["name"], r["end"]),
                                             k(r["end"] - r["base"]), mark, st))
        cur = max(cur, r["end"])
    if mem and cur < mem[0] + mem[1]:
        print("   0x%08X %-34s %-10s %s" % (cur, "空闲/未定义 .. 0x%08X" % (mem[0] + mem[1]),
                                          k(mem[0] + mem[1] - cur), ""))

    # uboot 传入的 DTB 地址指针
    if fdt_addr is not None:
        inside = next((r for r in rows if r["base"] <= fdt_addr < r["end"]), None)
        if inside:
            print("\n   ★ uboot → 内核 dtb 指针 = 0x%08X, 位于 【%s】 内 (+0x%X)"
                  % (fdt_addr, inside["name"], fdt_addr - inside["base"]))
        else:
            print("\n   ★ uboot → 内核 dtb 指针 = 0x%08X (不在任何已列区间内)" % fdt_addr)
        print("     注意: 该地址不是 dtsi 的 dtb_reserved 节点 —— uboot 另行放到 fdtcontroladdr,")
        print("           内核用 __atags_pointer 接收; 两者若落在不同地址, 需分别核对是否与池冲突。")

# ---------------------------------------------------------------- 调整方案

def _align4k(v):
    return (v + PAGE - 1) // PAGE * PAGE


def _hex(v):
    return "0x%08X" % v


def build_plans(regions, fdt_addr, mem, ks, cfg):
    """根据当前布局生成可执行的调整方案。
    只针对"能由改 dtsi 宏解决"的问题; 每条方案给出具体要改的宏与目标值。"""
    ok = [r for r in regions if r["status"] == "okay"]
    plans = []

    xip = next((r for r in ok if r.get("compat") == "anyka,xip-pool"), None)
    kxip = next((r for r in regions if r.get("compat") == "anyka,k-xip-pool"), None)
    dma = next((r for r in ok if "dma" in r["name"]), None)
    dtbn = next((r for r in ok if "dtb" in r["name"]), None)
    mem_lo, mem_hi = (mem[0], mem[0] + mem[1]) if mem else (0, 0)

    # --- 方案 Z: 冲突节点是非基线(客户自定义)且内核不引用 → 直接删节点最干净
    #     判据: 该 compatible 在内核源码/预编译镜像里无引用, 且基线 dtsi 都没有它。
    if dtbn and dma and dma["base"] <= dtbn["base"] < dma["base"] + dma["size"] \
            and not dtbn.get("baseline", True):
        plans.append({
            "id": "Z",
            "title": "删除非基线节点 %s(推荐, 最干净)" % dtbn["name"],
            "why": "%s 是客户自定义节点(基线 dtsi 无), 且内核未引用该 compatible; "
                   "它正落在 %s 内造成重叠, 直接删掉即可" % (dtbn["name"], dma["name"]),
            "edits": [],
            "node_deletes": [dtbn["name"]],
            "note": "删除后该 64KB 不再被预留, 回到 k_phymm 可用池。"
                    "若客户确实需要保留一块 DTB 保护区的语义, 改用方案 A 把它挪出 DMA。",
            "after": {},
        })

    # --- 方案 A: dtb_reserved 与 DMA 重叠 → 把 dtb 挪出 DMA
    #     若节点是基线的(不能删), A 才升为首选。
    _a_pref = dtbn is not None and dtbn.get("baseline", True)
    if dtbn and dma and dma["base"] <= dtbn["base"] < dma["base"] + dma["size"]:
        sz = dtbn["size"]
        new_dtb = _align4k(dma["base"] + dma["size"])
        if new_dtb + sz <= mem_hi:
            plans.append({
                "id": "A",
                "title": "把 dtb_reserved 移出 DMA 区%s" % ("(推荐)" if _a_pref else "(保留节点语义时用)"),
                "why": "%s 目前落在 %s 内, ion 分配会覆盖 DTB" % (dtbn["name"], dma["name"]),
                "edits": [
                    # DTB 紧跟 DMA 之后
                    ("define", "DTB_MEMORY_BASE", _hex(new_dtb),
                     "#define DTB_MEMORY_BASE      %s" % _hex(new_dtb)),
                ],
                "note": "同时确认 uboot fdtcontroladdr 是否也要跟着改(若固件实际用 dtb_reserved); 若 uboot 仍用 fdtcontroladdr, 本改动只修复『节点重叠』这一项",
                "after": {"dtb_base": new_dtb, "dtb_size": sz,
                          "dma_base": dma["base"], "dma_size": dma["size"]},
            })

    # --- 方案 B: fdtcontroladdr 落在内核 XIP 池内。
    #     优先"保持 app 池大小, 把内核池整体上移到 fdtcontroladdr 之下",
    #     只有空间实在不够才提示缩 app 池。
    if fdt_addr and kxip and xip:
        kb, ksz = kxip["base"], kxip["size"]
        if kb <= fdt_addr < kb + ksz:
            gap = fdt_addr - (xip["base"] + xip["size"])   # app 池尾到 fdt 之间的空隙
            if gap >= ksz:
                new_kbase = _align4k(fdt_addr - ksz)
                if new_kbase < xip["base"] + xip["size"]:
                    new_kbase = xip["base"] + xip["size"]
                plans.append({
                    "id": "B",
                    "title": "保持 app 池大小, 把内核池上移避开 fdtcontroladdr(推荐)",
                    "why": "fdtcontroladdr %s 落在 %s 内; 开内核池(CONFIG_XIP_KERNEL=y)会覆盖 DTB"
                           % (_hex(fdt_addr), kxip["name"]),
                    "edits": [
                        ("define", "K_XIP_MEMORY_BASE", _hex(new_kbase),
                         "#define K_XIP_MEMORY_BASE    %s" % _hex(new_kbase)),
                    ],
                    "note": "app 池保持 %d 页不变; 内核池 0x%08X → 0x%08X, 结束于 0x%08X(fdtcontroladdr 0x%08X 之前); K_XIP_MEMORY_SIZE 不变"
                            % (xip["size"] // PAGE, kb, new_kbase, new_kbase + ksz, fdt_addr),
                    "after": {"kxip_base": new_kbase, "kxip_end": new_kbase + ksz},
                })
            else:
                new_app_sz = max(PAGE, ((gap + xip["size"] - ksz) // PAGE) * PAGE)
                if new_app_sz < xip["size"]:
                    plans.append({
                        "id": "B",
                        "title": "缩小 app 池使内核池下移(空间不足时的妥协)",
                        "why": "fdtcontroladdr %s 落在 %s 内, 且 app 池与 fdt 之间只有 %s 空隙, 放不下内核池"
                               % (_hex(fdt_addr), kxip["name"], k(gap)),
                        "edits": [
                            ("define", "XIP_MEMORY_SIZE", "0x%06X" % new_app_sz,
                             "#define XIP_MEMORY_SIZE     0x%06X  /* %d x 4KB slots */"
                             % (new_app_sz, new_app_sz // PAGE)),
                        ],
                        "note": "app 池 %d → %d 页(少 %s), 内核池 base 随 K_XIP_MEMORY_BASE 宏重算"
                                % (xip["size"] // PAGE, new_app_sz // PAGE,
                                   k(xip["size"] - new_app_sz)),
                        "after": {"xip_size": new_app_sz},
                    })
            plans.append({
                "id": "C",
                "title": "改 uboot fdtcontroladdr 到空余区(不动 XIP 池)",
                "why": "不想动 dtsi 的池布局时, 把 DTB 挪到不被占用的地址",
                "edits": [],
                "env_edits": [("fdtcontroladdr",
                               _hex(_align4k(dma["base"] + dma["size"]) if dma else fdt_addr))],
                "note": "改的是 env(envtool/*.cfg 与 burntool 的 env img), 不是 dtsi; 改完要重烧 ENV 分区。若已新增 dtb_reserved 节点, 该地址还会被内核预留 —— 两者需同时改。",
                "after": {},
            })
    return plans


def print_plans(plans, f):
    if not plans:
        print("\n  没有可由改 dtsi/env 自动修复的问题。")
        return
    print("\n--- 调整方案(选一条用 --apply <ID> 落地) ---")
    for p in plans:
        print("\n  [%s] %s" % (p["id"], p["title"]))
        print("       原因: %s" % p["why"])
        for kind, name, val, line in p["edits"]:
            print("       dtsi 改动: %s → %s" % (name, val))
            print("                  %s" % line)
        for name in p.get("node_deletes", []):
            print("       dtsi 删除: 整个 %s 节点块" % name)
        for name, val in p.get("env_edits", []):
            print("       env 改动 : %s → %s" % (name, val))
        if p["note"]:
            print("       注意: %s" % p["note"])
    print("\n  用法: --apply A    (会先备份 .bak, 改完自动重跑校验)")


def delete_dtsi_node(lines, node_name):
    """删除 dtsi 里 `node_name: node_name@N { ... };` 整个块。
    用大括号配对定位, 只删这一个节点, 不碰相邻节点。返回 (新行列表, 是否删到)。"""
    start = None
    for i, ln in enumerate(lines):
        if re.match(r"\s*%s\s*:\s*%s@[0-9A-Fa-f]+\s*\{" % (re.escape(node_name), re.escape(node_name)), ln):
            start = i
            break
    if start is None:
        return lines, False
    depth = 0
    end = None
    for i in range(start, len(lines)):
        depth += lines[i].count("{") - lines[i].count("}")
        if depth <= 0 and i > start:
            end = i
            break
    if end is None:
        return lines, False
    # 连同前面紧邻的注释块一起删(节点通常有注释说明)
    blk_start = start
    j = start - 1
    while j >= 0 and (lines[j].strip().startswith("*") or lines[j].strip().startswith("/*")
                      or lines[j].strip() == ""):
        if lines[j].strip() == "" and not (j > 0 and (lines[j-1].strip().startswith("*")
                                                     or lines[j-1].strip().startswith("/*"))):
            break
        blk_start = j
        j -= 1
    return lines[:blk_start] + lines[end + 1:], True


def _within(path, root):
    """apply 只能改工程根内的文件 —— 防止路径穿越写坏外部文件。"""
    if not path or not root:
        return False
    try:
        rp = os.path.realpath(root)
        pp = os.path.realpath(path)
    except OSError:
        return False
    return pp == rp or pp.startswith(rp + os.sep)


def apply_plan(plan, dtsi_path, env_cfg_path, f, root=None):
    """落地一条方案: 备份 → 精确替换宏行 / env 行。返回改动的文件列表。
    所有写操作都限制在 root 内(见 _within)。"""
    import shutil
    changed = []
    for target in (dtsi_path, env_cfg_path):
        if target and root and not _within(target, root):
            f.fail("apply", "拒绝写入工程根外的文件: %s" % target)
            return changed
    node_dels = plan.get("node_deletes") or []
    if (plan["edits"] or node_dels) and dtsi_path and os.path.isfile(dtsi_path):
        bak = dtsi_path + ".bak"
        if not os.path.exists(bak):
            shutil.copy2(dtsi_path, bak)
        lines = read(dtsi_path).split("\n")
        for kind, name, val, newline in plan["edits"]:
            pat = re.compile(r"^\s*#define\s+%s\s+" % re.escape(name))
            hit = False
            for i, ln in enumerate(lines):
                if pat.match(ln):
                    lines[i] = newline
                    hit = True
                    break
            if not hit:
                # 没有就追加到第一个 #define 之后
                idx = next((i for i, ln in enumerate(lines) if ln.startswith("#define")), 0)
                lines.insert(idx, newline)
            print("   [改] %s: %s" % (name, val))
        for nd in node_dels:
            lines, ok = delete_dtsi_node(lines, nd)
            if ok:
                print("   [删] 节点 %s(含其注释)" % nd)
            else:
                f.warn("apply", "没找到节点 %s, 未删除" % nd)
        open(dtsi_path, "w").write("\n".join(lines))
        changed.append(dtsi_path)
        print("   备份: %s" % bak)

    for name, val in plan.get("env_edits", []):
        path = env_cfg_path
        if not path or not os.path.isfile(path):
            f.warn("apply", "找不到 env cfg, 跳过 %s" % name)
            continue
        bak = path + ".bak"
        if not os.path.exists(bak):
            shutil.copy2(path, bak)
        txt = read(path)
        new_txt, n = re.subn(r"(^\s*%s\s+)(0x[0-9A-Fa-f]+)" % re.escape(name),
                             lambda m: m.group(1) + val, txt, flags=re.M)
        if n == 0:
            new_txt = txt.rstrip("\n") + "\n %s %s\n" % (name, val)
        open(path, "w").write(new_txt)
        print("   [改] env %s → %s" % (name, val))
        print("   备份: %s" % bak)
        changed.append(path)
    return changed


def _recheck(plan, changed, f, dts_dir, dtb_path, dtc):
    """调整后立刻复查: 重新解析 dtsi, 确认目标冲突是否消失。
    注意: 改的是 dtsi 源, 编译后的 dtb 还是旧的 —— 复查基于源, 并提示要重编 DTB。"""
    dtsi = next((c for c in changed if c.endswith((".dtsi", ".dts"))), None)
    if not dtsi:
        return
    d = parse_dtsi(dtsi)
    regions = []
    for nd in d["nodes"]:
        if nd["base"] is None or not nd["size"]:
            continue
        regions.append({"name": nd["name"], "compat": nd["compat"],
                        "base": nd["base"], "size": nd["size"],
                        "status": nd["status"], "baseline": is_baseline_node(nd)})
    ok = [r for r in regions if r["status"] == "okay"]
    bad = False
    for i in range(len(ok)):
        for j in range(i + 1, len(ok)):
            a, b = ok[i], ok[j]
            if a["base"] < b["base"] + b["size"] and b["base"] < a["base"] + a["size"]:
                bad = True
                print("  [仍 FAIL] %s 与 %s 仍重叠" % (a["name"], b["name"]))
    if not bad:
        print("  ✓ 预留区不再重叠")
    for r in ok:
        print("    %-20s [0x%08X, 0x%08X) %s" % (r["name"], r["base"],
                                               r["base"] + r["size"], k(r["size"])))
    print("\n  注意: 改的是 dtsi 源文件, 编译产物 dtb 仍是旧的。")
    print("        需要重新 build dtb 并烧 DTB 分区, 才能在板上生效。")


# ---------------------------------------------------------------- 主流程

# ---------------------------------------------------------------- 自校验

VFY_SYMS = ["__post_load_start", "__post_data_start", "__post_text_start",
            "__post_rodata_start", "__post_rodata_end", "_heap_end",
            "__post_pinned_text_start", "__post_pinned_text_end",
            "__post_pinned_rodata_start", "__post_pinned_rodata_end"]


def find_nm(root, cfg):
    tool = cfg.get("CONFIG_TOOLCHAIN_PATH", "/opt/arm-alios-eabi")
    for name in ("arm-none-eabi-nm", "arm-none-eabi-gcc-nm"):
        p = os.path.join(tool, "bin", name)
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return None


def nm_symbols(nm, elf, names):
    import subprocess
    try:
        out = subprocess.run([nm, elf], shell=False, capture_output=True, text=True, timeout=60)
    except Exception as e:
        return None, str(e)
    if out.returncode != 0:
        return None, out.stderr.strip()[:200]
    res = {}
    want = set(names)
    for line in out.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[2] in want:
            try:
                res[parts[2]] = int(parts[0], 16)
            except ValueError:
                pass
    return res, None


def run_verify(root, cfg, chip, map_path, app_elf, env_rows, bt_dir, parsed, ks, f, P=None, dtb_path=None):
    """每一项都是"用另一条独立路径读同一个事实", 不一致就 FAIL。"""
    ver = {}
    scope = "verify"

    # 1. aos.map 解析 vs aos.elf 的 nm
    img_dir = (P or {}).get("image") or os.path.join(root, "image")
    elf = os.path.join(img_dir, "aos.elf")
    nm = find_nm(root, cfg)
    if not (nm and os.path.isfile(elf)):
        f.warn(scope, "缺 nm 或 aos.elf, 跳过符号复核")
    else:
        elf_syms, err = nm_symbols(nm, elf, VFY_SYMS)
        if not elf_syms:
            f.warn(scope, "nm 读 aos.elf 失败: %s" % (err or "无匹配符号"))
        elif not ks:
            f.warn(scope, "没解析到 aos.map, 无法比对符号")
        else:
            bad = []
            for name in VFY_SYMS:
                if name in ks and name in elf_syms and ks[name] != elf_syms[name]:
                    bad.append("%s map=0x%X nm=0x%X" % (name, ks[name], elf_syms[name]))
            if bad:
                f.fail(scope, "map 与 aos.elf 符号不一致: " + "; ".join(bad))
            else:
                hit = sum(1 for n in VFY_SYMS if n in ks and n in elf_syms)
                print("  aos.map ↔ aos.elf(nm): 共同边界符号 %d 个, 数值全部一致" % hit)
                ver["kernel_symbols"] = "ok(%d)" % hit

    # 2. app .preamble 解析 vs readelf section 表(用 .text 起址/末个文件段止址交叉)
    if app_elf and os.path.isfile(app_elf):
        readelf = os.path.join(os.path.dirname(nm), "arm-none-eabi-readelf") if nm else None
        if readelf and os.path.isfile(readelf):
            import subprocess
            try:
                out = subprocess.run([readelf, "-S", app_elf], shell=False, capture_output=True,
                                     text=True, timeout=60).stdout
            except Exception:
                out = ""
            secs = []
            for line in out.splitlines():
                m = re.match(r"\s*\[\s*\d+\]\s+(\S+)\s+(\S+)\s+([0-9a-fA-F]{8})\s+([0-9a-fA-F]{6})\s+([0-9a-fA-F]{6})", line)
                if m:
                    secs.append((m.group(1), int(m.group(3), 16), int(m.group(5), 16)))
            app = parse_app_elf(app_elf)
            if secs and app:
                # .preamble 的 Addr 应等于 text_start; 最后一个 ALLOC 段(.bss)起址应等于 zero_start
                pre = [s for s in secs if s[0] == ".preamble"]
                alloc = [s for s in secs if not s[0].startswith((".comment", ".ARM.attributes", ".shstrtab"))]
                ok = True
                if pre and pre[0][1] != app["text_start"]:
                    f.fail(scope, ".preamble Addr 0x%X ≠ preamble.text_start 0x%X"
                           % (pre[0][1], app["text_start"]))
                    ok = False
                if alloc:
                    last_addr = max(a + sz for _, a, sz in alloc)
                    if app["zero_start"] and last_addr > app["zero_start"] + app["bss_bytes"]:
                        f.fail(scope, "readelf 段末 0x%X 超出 preamble 描述范围" % last_addr)
                        ok = False
                if ok:
                    txt = sum(sz for n, a, sz in secs if n.startswith((".text", ".vectors")) and a < app["text_end"])
                    print("  app .preamble ↔ readelf: text_start 一致, text_end 0x%08X (段内 text %s)" %
                          (app["text_end"], k(txt)))
                    ver["app_preamble"] = "ok"
        else:
            f.warn(scope, "缺 readelf, 跳过 app 段复核")

    # 3. dtsi 解析 vs 编译后的 dtb(dtc 反编译)
    dtc = (P or {}).get("dtc") or ""
    dtb_name = cfg.get("CONFIG_DTB_NAME", "")
    # 注意: CONFIG_DTB_NAME 只决定 U-Boot 的 dtb(见 CLAUDE.md), 不是内核 DTB。
    # 内核真正烧的 dtb 由 burntool txt 写明 → 以它为准; 取不到再按板名/容量后缀猜。
    dtbs = sorted(x for x in os.listdir(img_dir) if x.endswith(".dtb")) if os.path.isdir(img_dir) else []
    cand = []
    # 客户已选定的 dtb 优先(与 A/B 段用的是同一份, 结论才对得上)
    if dtb_path and os.path.isfile(dtb_path):
        cand = [os.path.basename(dtb_path)]      # 用户/客户选定的, 最高优先
    if not cand:
        for e in env_rows:
            for (img, part) in (e.get("burntool") or {}):
                if part == "DTB" and img.endswith(".dtb") and img in dtbs:
                    cand = [img]
                    break
            if cand:
                break
    if not cand:
        cand = [x for x in dtbs if "CBDM" in x] or dtbs
        if cfg.get("CONFIG_DDR_16M") == "y":
            cand = [x for x in cand if "_16m" in x] or cand
        elif cfg.get("CONFIG_DDR_32M") == "y":
            cand = [x for x in cand if "_32m" in x] or cand
    if os.path.isfile(dtc) and cand:
        import subprocess
        dtb = os.path.join(img_dir, cand[0])
        try:
            dts_txt = subprocess.run([dtc, "-I", "dtb", "-O", "dts", dtb], shell=False,
                                     capture_output=True, text=True, timeout=60).stdout
        except Exception:
            dts_txt = ""
        pools = {}
        for m in re.finditer(r'compatible\s*=\s*"(anyka,(?:k-)?xip-pool)"(.*?)(?=\n\s*\};)', dts_txt, re.S):
            compat, blk = m.group(1), m.group(2)
            rm = re.search(r"reg\s*=\s*<\s*0x([0-9A-Fa-f]+)\s+0x([0-9A-Fa-f]+)\s*>", blk)
            st = re.search(r'status\s*=\s*"(\w+)"', blk)
            if rm:
                pools[compat] = (int(rm.group(1), 16), int(rm.group(2), 16),
                                 st.group(1) if st else "okay")
        xip_k = cfg.get("CONFIG_XIP_KERNEL", "n")
        if pools:
            print("  dtsi ↔ dtb(%s):" % cand[0])
            for compat, (b, s, st) in pools.items():
                print("    %-18s base 0x%08X size 0x%06X status=%s" % (compat, b, s, st))
            # 与源码解析比对
            src_pairs = []
            for d in parsed:
                for nd in d["nodes"]:
                    if nd["compat"] and nd["compat"] in pools:
                        src_pairs.append((os.path.basename(d["path"]), nd["compat"],
                                          nd["base"], nd["size"]))
            if src_pairs:
                same = sum(1 for _, c, b, s in src_pairs
                           if pools[c][0] == b and pools[c][1] == s)
                print("    %d 份 dtsi 中 %d 份的 base/size 与 dtb 一致" % (len(src_pairs), same))
                if same == 0:
                    f.fail(scope, "没有任何 dtsi 的池 base/size 与 dtb 一致")
            # status 期望 vs 实际(核心门控校验)
            if cfg.get("CONFIG_XIP") == "y":
                if "anyka,xip-pool" in pools and pools["anyka,xip-pool"][2] != "okay":
                    f.fail(scope, "CONFIG_XIP=y 但 dtb 里 anyka,xip-pool 仍是 disabled")
                if xip_k != "n" and "anyka,k-xip-pool" in pools and pools["anyka,k-xip-pool"][2] != "okay":
                    f.fail(scope, "CONFIG_XIP_KERNEL=%s 但 dtb 里 anyka,k-xip-pool 仍是 disabled" % xip_k)
                if xip_k == "n" and "anyka,k-xip-pool" in pools and pools["anyka,k-xip-pool"][2] == "okay":
                    f.fail(scope, "单池构建(CONFIG_XIP_KERNEL=n) 但 dtb 里内核池是 okay, 会白占 DDR")
                if pools.get("anyka,xip-pool", (0, 0, ""))[2] == "okay":
                    print("    ✓ status 门控与 CONFIG_XIP/CONFIG_XIP_KERNEL 一致")
                    ver["dtb_status"] = "ok"
            ver["dtb_pools"] = {c: list(v) for c, v in pools.items()}
    else:
        f.warn(scope, "缺 dtc 或 %s 的 dtb, 跳过 DTB 复核" % dtb_name)

    # 4. env cfg 的 mtdparts vs burntool img 里真正烧入的 env 内容
    bt_imgs = [x for x in os.listdir(bt_dir)] if os.path.isdir(bt_dir) else []
    checked = 0
    for x in bt_imgs:
        if not (x.startswith("env_uboot_") and x.endswith(".img")):
            continue
        p = os.path.join(bt_dir, x)
        raw = open(p, "rb").read()
        m = re.search(rb"mtdparts=spi-nor:([^ \x00\"]+)", raw)
        if not m:
            continue
        img_spec = m.group(1).decode(errors="replace")
        # 找同名 env cfg 对比
        cfg_name = x[:-4] + ".cfg"
        src = os.path.join((P or {}).get("env") or "", cfg_name)
        if os.path.isfile(src):
            env = parse_env_cfg(src)
            if env and env["raw"] != img_spec:
                f.fail(scope, "%s 内的 mtdparts 与 configs/env/%s 不一致(img 才是真正烧入的)"
                       % (x, cfg_name))
            elif env:
                checked += 1
    if checked:
        print("  burntool img ↔ env cfg: %d 份 mtdparts 完全一致" % checked)
        ver["burntool_img"] = "ok(%d)" % checked
    elif bt_imgs:
        f.warn(scope, "burntool 目录下没找到可对比的 env img")

    return ver


def analyze_one(dtb_path, dtb_name, args, dts_dir, image_dir, env_dir, bt_dir, cfg, P, bt_sel=None,
                bt_explicit=False):
    """针对一份 dtb 做完整分析; 返回 {"dtb","result","findings"}。"""
    root = P.get("root")
    chip = cfg.get("CONFIG_CHIP_SERIES", "AK3918AV130")
    xip = cfg.get("CONFIG_XIP", "n")
    xip_k = cfg.get("CONFIG_XIP_KERNEL", "n")
    ddr16 = cfg.get("CONFIG_DDR_16M") == "y"
    ddr32 = cfg.get("CONFIG_DDR_32M") == "y"
    mode = ("双池(kernel+app swap)" if xip == "y" and xip_k != "n"
            else "单池 app swap, 内核池不预留" if xip == "y"
            else "XIP 关闭")
    f = Findings()
    result = {"dtb": dtb_name, "config": cfg}

    # 由选中的 dtb 反查对应的 dtsi —— 只分析这一份, 结论才不会被别的板型污染
    parsed = []
    dtsi_name = args.dtsi or dtsi_from_dtb_name(dtb_name)
    cand = os.path.join(dts_dir, dtsi_name)
    if os.path.isfile(cand):
        parsed.append(parse_dtsi(cand))
        print("  对应 dtsi: %s" % dtsi_name)
    else:
        f.warn("dts", "找不到 %s, 退回只按 dtb 内容判断" % dtsi_name)

    # 只在本工程根内找; 找不到就是找不到 —— 绝不跨目录到父工程(sky130c 开发树)取源码,
    # 那是另一份构建, 版本可能不同, 拿来解释本 SDK 的行为结论不可靠。
    cap = None
    eval_cap = None
    for hdr in ("os/aos_bengine/include/remap_pool_priv.h",
                "os/kernel/kernel/core/bengine/include/remap_pool.h"):
        p = os.path.join(root, hdr)
        if not os.path.isfile(p):
            continue
        txt = read(p)
        if cap is None:
            m = re.search(r"#define\s+REMAP_MAX_PAGE_CNT\s+(\d+)", txt)
            if m:
                cap = (int(m.group(1)), hdr)
        if eval_cap is None:
            m = re.search(r"#define\s+REMAP_MAX_EVAL\s+(\d+)", txt)
            if m:
                eval_cap = int(m.group(1))

    print("\n--- A. DDR 预留池 (dtsi 单源) ---")
    if cap:
        print("槽表上限 REMAP_MAX_PAGE_CNT=%d (%s) = %s" % (cap[0], cap[1], k(cap[0] * PAGE)))
    else:
        f.warn("cap", "本工程内未找到 REMAP_MAX_PAGE_CNT 定义(交付 SDK 常不带 bengine 源码); "
                      "池总和的截断风险未校验。按源码不可越界的约定, 不去父工程取该值")
    if eval_cap:
        print("EVAL 软驱逐缓冲 REMAP_MAX_EVAL=%d 页 (常驻 DDR 但不常映射)")
    elif cap is None:
        print("EVAL 软驱逐缓冲 REMAP_MAX_EVAL: 本工程内未定义(同上, 未校验)")

    # 池总和超 512 页会被 remap_pool_init 静默截断; 拿不到 cap 时用源码默认值提示, 但标明未经核实
    cap_for_check = cap[0] if cap else None
    cap_unverified = cap is None
    ddr_choice = ("16m" if ddr16 else "32m" if ddr32 else "64m")
    pool_report = []
    for d in parsed:
        base_name = os.path.basename(d["path"])
        is_choice = ((ddr_choice == "16m" and base_name.endswith("_16m.dtsi"))
                     or (ddr_choice == "32m" and base_name.endswith("_32m.dtsi"))
                     or (ddr_choice == "64m" and base_name == "sky_ak3918av130.dtsi"))
        tag = "  ← 与 CONFIG_DDR_%s 对应" % (ddr_choice.upper().replace("M", "M")) if is_choice else ""
        print("\n  [%s]%s" % (base_name, tag))
        mem = d["memory"]
        if mem:
            print("    DDR  : 0x%08X + %s (到 0x%08X)" % (mem[0], k(mem[1]), mem[0] + mem[1]))
        else:
            f.warn(base_name, "没有解析到 /memory 节点")
        app_b, app_s = pool_define_pair(d, "XIP_MEMORY_BASE", "XIP_MEMORY_SIZE")
        krn_b, krn_s = pool_define_pair(d, "K_XIP_MEMORY_BASE", "K_XIP_MEMORY_SIZE")
        row = {"dtsi": base_name, "ddr": mem, "app": None, "kern": None}
        if app_b is not None:
            print("    app 池: 0x%08X + 0x%06X  = %s (%s)" % (app_b, app_s, k(app_s), pgs(app_s)))
            row["app"] = (app_b, app_s)
        else:
            f.warn(base_name, "缺 XIP_MEMORY_BASE/SIZE 宏")
        if krn_b is not None:
            print("    kern池: 0x%08X + 0x%06X  = %s (%s)" % (krn_b, krn_s, k(krn_s), pgs(krn_s)))
            row["kern"] = (krn_b, krn_s)
        elif xip_k != "n":
            f.warn(base_name, "缺 K_XIP_MEMORY_BASE/SIZE 宏(双池构建必须有)")
        else:
            print("    kern池: 未定义(单池模式, 内核池并入 app 池)")

        # 节点 status
        for nd in d["nodes"]:
            st = "okay" if nd["status"] == "okay" else "disabled(构建时由 build_dtb.sh 翻转)"
            tag = "" if is_baseline_node(nd) else "   ★ 非基线节点(客户/项目自定义)"
            print("    节点 %-16s compatible=%-20s %s%s" % (
                nd["name"] + ":", nd["compat"] or "-", st, tag))

        # --- 注释过期检测: 宏值改过但注释/文件头布局图没跟着改
        stale = check_stale_comments(d["path"], d["defines"])
        for msg in stale:
            f.warn(base_name, msg)

        # --- 池/DTB 区间是否越进 DMA(即使对应节点 disabled, 也要提醒开池后会撞)
        dma_b = d["defines"].get("DMA_MEMORY_BASE")
        if dma_b is not None:
            for label, b, sz in (("app 池", app_b, app_s), ("kern 池", krn_b, krn_s)):
                if b is None or not sz:
                    continue
                if b + sz > dma_b:
                    over = b + sz - dma_b
                    f.warn(base_name, "%s 结束于 0x%08X, 越过 DMA 起点 0x%08X %s"
                           % (label, b + sz, dma_b, k(over)))

        # 校验: 对齐 / cap / 范围 / 重叠
        if app_b is not None:
            if app_s % PAGE or app_b % PAGE:
                f.fail(base_name, "app 池未 4K 对齐")
            if app_s < PAGE:
                f.fail(base_name, "app 池小于 1 页")
        if krn_b is not None:
            if krn_s % PAGE or krn_b % PAGE:
                f.fail(base_name, "kern 池未 4K 对齐")
        total_pages = 0
        if xip_k != "n" and krn_s is not None and app_s is not None:
            total_pages = (krn_s + app_s) // PAGE
            if cap_for_check and total_pages > cap_for_check:
                f.fail(base_name, "池总和 %d 页 > REMAP_MAX_PAGE_CNT=%d, 内核池保满、app 池被截断"
                       % (total_pages, cap_for_check))
            elif cap_for_check:
                f.info(base_name, "池总和 %d/%d 页, 余 %d 页可分配" %
                       (total_pages, cap_for_check, cap_for_check - total_pages))
        elif xip != "y" and (app_s or krn_s):
            f.warn(base_name, "CONFIG_XIP=n 但 dtsi 仍定义池宏(节点保持 disabled, 不占 DDR, 仅注释误导)")

        for b, s, nm in ((app_b, app_s, "app 池"), (krn_b, krn_s, "kern 池")):
            if b is None or s is None:
                continue
            if mem and not (mem[0] <= b and b + s <= mem[0] + mem[1]):
                f.fail(base_name, "%s [0x%08X,0x%08X) 超出 DDR [0x%08X,0x%08X)" %
                       (nm, b, b + s, mem[0], mem[0] + mem[1]))
        pool_report.append(row)
    result["pools"] = pool_report

    # ---- B. 换页工作集
    print("\n--- B. 换页工作集 (镜像实际尺寸) ---")
    map_path = args.map or os.path.join(image_dir, "aos.map")
    syms = parse_map(map_path)
    ks = kernel_space(syms)
    if not ks:
        f.warn("aos.map", "未解析到 post_load 边界符号, 跳过内核工作集统计(先 build)")
    else:
        print("  aos.map: %s" % map_path)
        print("  kernel post_load swap range: 0x%08X - 0x%08X  = %s (%s)" %
              (ks["start"], ks["end"], k(ks["swap_bytes"]), pgs(ks["swap_bytes"])))
        if "post_text" in ks:
            print("    其中 .post_text %s + .post_rodata %s" % (k(ks["post_text"]), k(ks["post_rodata"])))
            print("    pinned(常驻池内不驱逐): text %s + rodata %s = %s (%s)" %
                  (k(ks["pinned_text"]), k(ks["pinned_rodata"]),
                   k(ks["pinned_bytes"]), pgs(ks["pinned_bytes"])))
        if "_heap_end" in ks:
            print("  内核静态结束(_heap_end): 0x%08X" % ks["_heap_end"])
            for row in pool_report:
                pools = [x for x in (row["app"], row["kern"]) if x]
                if pools:
                    low = min(p[0] for p in pools)
                    if low < ks["_heap_end"]:
                        f.fail(row["dtsi"], "池起点 0x%08X < 内核静态结束 0x%08X(会踩内核 .bss/堆)"
                               % (low, ks["_heap_end"]))
        result["kernel"] = ks

    # app ELF
    app_elf = args.app_elf
    if not app_elf:
        user_elf = cfg.get("CONFIG_USER_ELF", "").strip()
        cands = []
        if user_elf:
            cands.append(os.path.join(image_dir, user_elf))
        cands += [os.path.join(image_dir, "user.strip.elf"),
                  os.path.join(image_dir, "user.elf")]
        for c in cands:
            if os.path.isfile(c):
                app_elf = c
                break
    app = parse_app_elf(app_elf) if app_elf else None
    if not app:
        f.warn("app ELF", "未找到可解析的应用 ELF(%s), 跳过 app 工作集统计" % (app_elf or "无"))
    else:
        print("\n  app ELF: %s (文件 %s)" % (app["path"], k(app["file_bytes"])))
        print("    text+rodata: 0x%08X - 0x%08X = %s (%s)" %
              (app["text_start"], app["text_end"], k(app["text_bytes"]), pgs(app["text_bytes"])))
        print("    data %s / bss %s (常驻, 不进池)" % (k(app["data_bytes"]), k(app["bss_bytes"])))
        print("    text 头部 CONFIG_REMAP_PIN_TEXT_HEAD=32KB 恒 pinned")
        result["app"] = app

    # 工作集 vs 池
    print("\n  工作集 / 池 对比(按 CONFIG_DDR 对应的变体):")
    pick = None
    for row in pool_report:
        if ((ddr_choice == "16m" and row["dtsi"].endswith("_16m.dtsi") and "1mp" not in row["dtsi"])
                or (ddr_choice == "32m" and row["dtsi"].endswith("_32m.dtsi"))
                or (ddr_choice == "64m" and row["dtsi"] == "sky_ak3918av130.dtsi")):
            pick = row
    if pick is None and pool_report:
        pick = pool_report[0]
    if pick:
        if ks and pick["kern"]:
            need = ks["swap_pages"]
            have = pick["kern"][1] // PAGE
            print("    kern: 需要 %d 页(post_load 全量) vs 池 %d 页 → %s" %
                  (need, have, "工作集>池, 必然持续换出" if need > have else "可全覆盖"))
            if need > have:
                f.info(pick["dtsi"], "kern 池 %d 页 < post_load %d 页: 稳态必有驱逐; "
                                     "是否可接受看运行期 evict 速率与 hot 页占比" % (have, need))
                if "pinned_pages" in ks:
                    f.info(pick["dtsi"], "其中 pinned %d 页常驻占池, 可换页只剩 %d 页" %
                           (ks["pinned_pages"], max(0, have - ks["pinned_pages"])))
        if app and pick["app"]:
            need = app["text_pages"]
            have = pick["app"][1] // PAGE
            print("    app : 需要 %d 页(text+rodata) vs 池 %d 页 → %s" %
                  (need, have, "工作集>池, 按需换页" if need > have else "可全覆盖"))
            if need > have:
                f.info(pick["dtsi"], "app 池 %d 页 < app text %d 页: 依 LFU 保证热页驻留" % (have, need))
        total_bytes = 0
        for key in ("app", "kern"):
            if pick.get(key):
                total_bytes += pick[key][1]
        print("    两池合计 %s, 这部分 DDR 应用不可用(计入 meminfo 3.6)" % k(total_bytes))

    # ---- B2. 运行期(可选)
    if args.xip_log:
        print("\n--- B2. 运行期 xip_stat 判读 ---")
        if not os.path.isfile(args.xip_log):
            f.fail("xip_log", "文件不存在: %s" % args.xip_log)
        else:
            samples = parse_xip_log(args.xip_log)
            summ = log_summary(samples)
            print("  %s: %d 个采样, 跨度 %.1f s" %
                  (os.path.basename(args.xip_log), len(samples),
                   (samples[-1]["ts"] - samples[0]["ts"]) / 1000.0 if samples else 0))
            if not summ:
                f.warn("xip_log", "解析到 %d 个采样, 不足以求速率(需 >=2)" % len(samples))
            for pool in ("kern", "app"):
                s = summ.get(pool)
                if not s:
                    continue
                print("  %-4s 槽 %d: used %d pin %d hot %d free %d | swap_in %.2f 次/s  evict %.2f 次/s"
                      % (pool, s["total_pages"], s["used"], s["pin"], s["hot"], s["free"],
                         s["swap_in_per_s"], s["evict_per_s"]))
                print("       evict/swap_in=%.2f  hot/total=%.2f"
                      % (s["evict_ratio"], s["hot_ratio"]))
                # 判读阈值(经验值, 需结合场景人工确认)
                if s["evict_per_s"] > 50 and s["evict_ratio"] > 0.9:
                    f.warn("xip_log:" + pool,
                           "驱逐 %.0f 次/s 且几乎每次换入都驱逐 → 池显著不足或工作集热点过窄"
                           % s["evict_per_s"])
                if s["free"] > 0 and s["evict_per_s"] > 1:
                    f.warn("xip_log:" + pool, "仍有 %d 空闲槽却持续驱逐, 疑似 pin/策略问题" % s["free"])
                # 账本自洽: used + free == total(used 含 pinned/hot/eval 子项, 不重复相加)
                if s["total_pages"] and s["used"] + s["free"] != s["total_pages"]:
                    f.warn("xip_log:" + pool, "used %d + free %d ≠ total %d, 日志列可能错位"
                           % (s["used"], s["free"], s["total_pages"]))
            result["runtime"] = summ
            if summ:
                for pool, s in summ.items():
                    if pick and pick.get(pool):
                        have = pick[pool][1] // PAGE
                        if s["total_pages"] != have:
                            f.warn("xip_log:" + pool,
                                   "日志里槽数 %d ≠ 当前 dtsi %d 页, 日志与固件/DTB 不同批, 结论不可直接套用"
                                   % (s["total_pages"], have))

    # ---- C. DDR 预留区冲突(XIP 池 vs DMA / DTB / minisys / 内核)
    print("\n--- C. XIP 池与其它 DDR 预留区 ---")
    regions = []
    for d in parsed:
        base_name = os.path.basename(d["path"])
        for nd in d["nodes"]:
            if nd["base"] is None or not nd["size"]:
                continue
            # 只关心实际预留(okay)的区; disabled 的单独列出但不参与冲突判定
            regions.append({
                "name": nd["name"], "compat": nd["compat"],
                "base": nd["base"], "size": nd["size"],
                "status": nd["status"], "src": base_name,
                "baseline": is_baseline_node(nd),
            })

    # uboot 把 DTB 读到哪里并传给内核: env 的 fdtcontroladdr。
    #
    # 取证链(自准到宽, 每步都记录来源):
    #   1) 烧录配置 config_*.txt → 它 download_to_nand 里烧的 ENV 镜像文件,
    #      那个文件才是真正写进 flash 的环境变量(烧录工具实际读的就是它);
    #   2) 从该镜像里取 fdtcontroladdr;
    #   3) 取不到再退到 envtool/*.cfg(源副本) 与其它 img, 但标注"未按烧录配置确认"。
    # fdtcontroladdr 两种写法都认: "fdtcontroladdr 0x805F0000"(cfg) 与 "fdtcontroladdr=0x...".
    fdt_addr = None
    fdt_src = None
    _pat = re.compile(r"fdtcontroladdr\s*=?\s*(0x[0-9A-Fa-f]+)")

    def _read_text(path):
        raw = open(path, "rb").read()
        # env img 常是混合体: 当前生效的 key=value 是 ASCII, 后面的旧数据是 UTF-16LE;
        # 用 latin-1 读不会失败, 且 ASCII 段能原样保留, 正则一定匹配得到。
        for enc in ("latin-1", "utf-8", "utf-16-le"):
            try:
                t = raw.decode(enc)
            except Exception:
                continue
            if "fdtcontroladdr" in t:
                return t
        return raw.decode("latin-1", "ignore")

    def _grab(path):
        try:
            m = _pat.search(_read_text(path))
            return int(m.group(1), 16) if m else None
        except OSError:
            return None

    # 1) 按烧录配置确定的 ENV 镜像
    if bt_sel and bt_dir:
        chosen_txt = os.path.join(bt_dir, bt_sel[0])
        bt = parse_burntool_txt(chosen_txt) or {}
        env_imgs = []
        for (img, part) in bt:
            if part in ("ENV", "ENVBK") and img.endswith(".img") and img not in env_imgs:
                env_imgs.append(img)
        for img in env_imgs:
            cand = os.path.join(bt_dir, img)
            v = _grab(cand)
            if v is not None:
                fdt_addr = (v, img)
                fdt_src = "%s (由烧录配置 %s 的 ENV 镜像确定)" % (img, bt_sel[0])
                break
        if fdt_addr is None and env_imgs:
            print("\n  注意: 烧录配置 %s 指定的 ENV 镜像 %s 里没读到 fdtcontroladdr, 退回其它来源"
                  % (bt_sel[0], ",".join(env_imgs)))

    # 2) 退路: envtool cfg / 各 img, 优先当前容量变体
    if fdt_addr is None:
        cap_tok = "16m" if ddr16 else "32m" if ddr32 else None
        _cands = []
        if os.path.isdir(env_dir):
            _cands += [os.path.join(env_dir, x) for x in sorted(os.listdir(env_dir)) if x.endswith(".cfg")]
        if bt_dir and os.path.isdir(bt_dir):
            _cands += [os.path.join(bt_dir, x) for x in sorted(os.listdir(bt_dir))
                       if x.startswith("env_uboot") and x.endswith(".img")]
        _ordered = ([c for c in _cands if cap_tok and cap_tok in os.path.basename(c).lower()]
                    + [c for c in _cands if not (cap_tok and cap_tok in os.path.basename(c).lower())])
        for c in _ordered:
            v = _grab(c)
            if v is not None:
                fdt_addr = (v, os.path.basename(c))
                fdt_src = os.path.basename(c) + " (未按烧录配置确认)"
                break

    ok_regions = [r for r in regions if r["status"] == "okay"]
    print("  实际预留区(okay):")
    if not ok_regions:
        print("    (无)")
    for r in sorted(ok_regions, key=lambda x: x["base"]):
        tag = ""
        if r["compat"] and "xip-pool" in r["compat"]:
            tag = "  ← XIP 池"
        if not r.get("baseline", True):
            tag += "  ★非基线(客户自定义)"
        print("    %-20s [0x%08X, 0x%08X)  %6s%s"
              % (r["name"], r["base"], r["base"] + r["size"], k(r["size"]), tag))
    dis = [r for r in regions if r["status"] != "okay"]
    if dis:
        print("  未启用区(disabled, 不占 DDR): %s" % ", ".join(r["name"] for r in dis))

    # uboot 传入的 DTB 地址: 内核 __atags_pointer = bootm 的 fdt 参数 = fdtcontroladdr
    if fdt_addr:
        addr = fdt_addr[0]
        confirmed = bt_explicit and not fdt_src.endswith("(未按烧录配置确认)")
        print("\n  【DTB 地址取证链】烧录配置 → ENV 镜像 → fdtcontroladdr → 内核")
        if confirmed:
            print("    ① 烧录配置 : %s   ← 已指定, 链条完整" % bt_sel[0])
        else:
            print("    ① 烧录配置 : (未指定)   ⚠ 本条链未经烧录配置确认, 仅供参考")
        print("    ② ENV 镜像 : %s  ← 写进 flash 的环境变量文件" % fdt_src.split(" (")[0])
        print("    ③ fdtcontroladdr = 0x%08X   ← 从②读出, 这就是 DTB 落点" % addr)
        print("    ④ uboot    : read_dtb 把 DTB 读到此地址 → bootm ${loadaddr} - ${fdtcontroladdr}")
        print("    ⑤ 内核     : __atags_pointer = 该地址 → of_fdt_unflatten_tree()")
        print("    ⇒ 要和 XIP 池比对的, 是③这个地址, 不是 dtsi 里的 dtb_reserved 节点")
        if not confirmed:
            print("    ⇒ 想按实际烧录确认: 加 --bt <编号> 指定烧录配置")
        hit = [r for r in regions if r["base"] <= addr < r["base"] + r["size"]]
        for r in hit:
            if r["status"] == "okay":
                f.fail("dtb-addr", "uboot 传入的 DTB 地址 0x%08X 落在已预留区 %s [0x%08X,0x%08X) 内(+0x%X); "
                                   "该区若被使用会覆盖 DTB" % (addr, r["name"], r["base"],
                                                            r["base"] + r["size"], addr - r["base"]))
            else:
                f.warn("dtb-addr", "uboot 传入的 DTB 地址 0x%08X 落在 %s [0x%08X,0x%08X) 内(+0x%X), "
                                   "但该节点当前 disabled; 一旦启用 %s 就会覆盖 DTB"
                       % (addr, r["name"], r["base"], r["base"] + r["size"],
                          addr - r["base"], r["name"]))
        if not hit:
            print("    ✓ 不与任何预留区冲突")
        # dtb_reserved 节点保护的地址是否等于 uboot 实际放 DTB 的地址?
        # 不等时该节点就是无效保护: 它守护的那块没人用, 真正需要保护的地址反而裸奔。
        dtb_nodes = [r for r in regions if r.get("compat") == "anyka,dtb-reserved"]
        for r in dtb_nodes:
            if addr not in range(r["base"], r["base"] + r["size"]):
                f.warn("dtb-addr", "%s 预留 [0x%08X,0x%08X) 但 uboot 实际把 DTB 放在 0x%08X —— "
                                   "该节点守护的地址无人使用, 属无效保护(基线 dtsi 本就没有这个节点)"
                       % (r["name"], r["base"], r["base"] + r["size"], addr))
    else:
        f.warn("dtb-addr", "没找到 fdtcontroladdr, 无法核对 uboot 传入的 DTB 地址是否与池冲突")

    # 两两重叠(只看 okay 的)
    print("\n  预留区两两重叠(仅 okay):")
    found = False
    for i in range(len(ok_regions)):
        for j in range(i + 1, len(ok_regions)):
            a, b = ok_regions[i], ok_regions[j]
            a1, b1 = a["base"] + a["size"], b["base"] + b["size"]
            if a["base"] < b1 and b["base"] < a1:
                ov = min(a1, b1) - max(a["base"], b["base"])
                found = True
                custom = [r["name"] for r in (a, b) if not r.get("baseline", True)]
                extra = ("【%s 是非基线节点(客户自定义), 该冲突源自客户添加的预留区】"
                         % ",".join(custom)) if custom else ""
                f.fail(os.path.basename(a["src"]), "%s 与 %s 重叠 %s [0x%08X,0x%08X)%s"
                       % (a["name"], b["name"], k(ov), max(a["base"], b["base"]),
                          max(a["base"], b["base"]) + ov, extra))
    if not found:
        print("    ✓ 无重叠")

    # XIP 池是否落在 DDR 范围内 / 低于内核静态结束
    for r in ok_regions:
        if not (r["compat"] and "xip-pool" in r["compat"]):
            continue
        if ks and "_heap_end" in ks and r["base"] < ks["_heap_end"]:
            f.fail(os.path.basename(r["src"]), "%s 起点 0x%08X < 内核静态结束 0x%08X(会踩内核 .bss/堆)"
                   % (r["name"], r["base"], ks["_heap_end"]))
        mem = next((d["memory"] for d in parsed if d["memory"]), None)
        if mem and not (mem[0] <= r["base"] and r["base"] + r["size"] <= mem[0] + mem[1]):
            f.fail(os.path.basename(r["src"]), "%s [0x%08X,0x%08X) 超出 DDR [0x%08X,0x%08X)"
                   % (r["name"], r["base"], r["base"] + r["size"], mem[0], mem[0] + mem[1]))

    result["regions"] = regions
    result["fdt_addr"] = fdt_addr[0] if fdt_addr else None

    # ---- D. 完整 DDR 内存布局
    _mem = next((d["memory"] for d in parsed if d["memory"]), None)
    _app = None
    render_layout(regions, fdt_addr[0] if fdt_addr else None, _mem, ks, _app,
                  _mem[1] if _mem else None)

    # ---- 调整方案
    plans = build_plans(regions, fdt_addr[0] if fdt_addr else None, _mem, ks, cfg)
    plan_by_id = {pl["id"]: pl for pl in plans}
    if args.plan or args.apply:
        print_plans(plans, f)
    if args.apply:
        chosen = plan_by_id.get(str(args.apply).strip().upper())
        if not chosen:
            f.fail("apply", "没有方案 %s(可用: %s)" % (args.apply, ",".join(plan_by_id) or "无"))
        else:
            dtsi_path = os.path.join(dts_dir, os.path.basename(parsed[0]["path"])) if parsed else None
            env_cfg = None
            if bt_sel and os.path.isdir(env_dir):
                suite = re.sub(r"^config_(spl|uboot)_[a-z]+_[a-z]+_", "", bt_sel[0])[:-4]
                hits = [x for x in sorted(os.listdir(env_dir))
                        if x.endswith(".cfg") and suite.replace("_", "").lower()
                        in x.replace("_", "").lower()]
                env_cfg = os.path.join(env_dir, hits[0]) if hits else None
            print("\n--- 应用方案 %s ---" % chosen["id"])
            changed = apply_plan(chosen, dtsi_path, env_cfg, f, root=P.get("root"))
            if changed:
                print("\n--- 调整后复查 ---")
                _recheck(chosen, changed, f, dts_dir, dtb_path, P.get("dtc"))
                # 用改后的文件整体重跑一遍, 结论表也刷新(否则仍显示改动前的 FAIL)
                sub = copy.copy(args)
                sub.apply = None
                sub.plan = False
                sub.verify = False
                sub.dtsi = os.path.basename(parsed[0]["path"]) if parsed else args.dtsi
                print("\n" + "=" * 78)
                print("--- 调整后完整重检 ---")
                print("=" * 78)
                return analyze_one(dtb_path, dtb_name, sub, dts_dir, image_dir,
                                   env_dir, bt_dir, cfg, P, bt_sel, bt_explicit)
    result["plans"] = [{"id": p["id"], "title": p["title"], "edits": p["edits"],
                        "env_edits": p.get("env_edits", [])} for p in plans]

    # ---- E. 用编译产物复核脚本自身解析(--verify)
    if args.verify:
        print("\n--- E. 自校验(编译产物 vs 源码解析) ---")
        ver = run_verify(root, cfg, chip, map_path, app_elf, [], bt_dir, parsed, ks, f, P, dtb_path)
        result["verify"] = ver


    result["findings"] = f.items
    return {"dtb": dtb_name, "result": result, "findings": f}



def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=None)
    ap.add_argument("--dtsi", default=None, help="只分析指定 dtsi 变体(文件名)")
    ap.add_argument("--json", default=None)
    ap.add_argument("--map", default=None)
    ap.add_argument("--app-elf", default=None)
    ap.add_argument("--xip-log", default=None,
                    help="xip_stat 串口日志; 给了才做运行期判读(静态扫描本身不需要)")
    ap.add_argument("--verify", action="store_true",
                    help="用编译产物(nm/readelf/dtb/burntool img)复核脚本自身解析结果")
    ap.add_argument("--dts", default=None,
                    help="按 dts 源文件选择(编号/文件名), 自动匹配同名 dtb; 改配置改的是 dts, 通常是首选")
    ap.add_argument("--dtb", default=None,
                    help="指定要检查的 dtb(文件名或路径)。SDK 里 dtb 有十几份, 必须由客户选")
    ap.add_argument("--plan", action="store_true",
                    help="生成调整方案(改哪些宏/改到什么值), 不改文件")
    ap.add_argument("--apply", default=None,
                    help="落地指定方案(如 --apply A); 先备份 .bak, 改完自动重跑校验")
    ap.add_argument("--list-dtb", action="store_true",
                    help="只列出可选的 dtb / dts / config_*.txt, 不分析")
    ap.add_argument("--bt", default=None,
                    help="指定烧录配置 config_*.txt(编号或文件名); 默认取与选中 dtb 匹配的那份")
    args = ap.parse_args()

    root = args.root or find_root(os.getcwd())
    if not root:
        print("当前目录 %s 向上找不到工程根。" % os.getcwd(), file=sys.stderr)
        cand = candidates_near(os.getcwd())
        if cand:
            print("邻近可用的工程根(请用 --root 明确指定, 脚本不会自动跳过去):", file=sys.stderr)
            for c in cand:
                print("  --root %s   [%s]" % (c, detect_layout(c)), file=sys.stderr)
        else:
            print("也没有找到邻近的工程根。请 cd 到工程目录, 或用 --root 指定。", file=sys.stderr)
        return 2
    layout = detect_layout(root)
    try:
        cwd = os.path.abspath(os.getcwd())
        r = os.path.abspath(root)
        if cwd != r and not cwd.startswith(r + os.sep):
            print("[提示] cwd=%s 不在 --root=%s 之下; 分析只读取 --root 内的文件, 不会越界" % (cwd, r))
    except Exception:
        pass
    cfg = parse_config_mk(layout_paths(root, layout)["config_mk"])
    P = layout_paths(root, layout, cfg)
    P["root"] = root
    f = Findings()
    result = {"root": root, "layout": layout, "config": cfg}

    chip = cfg.get("CONFIG_CHIP_SERIES", "AK3918AV130")
    dts_dir = P["dts"]
    image_dir = P["image"]
    env_dir = P["env"]
    bt_dir = P["burntool"]

    # ---- 0. 开关与工具链口径
    xip = cfg.get("CONFIG_XIP", "n")
    xip_k = cfg.get("CONFIG_XIP_KERNEL", "n")
    ddr16 = cfg.get("CONFIG_DDR_16M") == "y"
    ddr32 = cfg.get("CONFIG_DDR_32M") == "y"
    mode = ("双池(kernel+app swap)" if xip == "y" and xip_k != "n"
            else "单池 app swap, 内核池不预留" if xip == "y"
            else "XIP 关闭")
    print("=" * 78)
    print("130c XIP 空间扫描  root=%s" % root)
    print("=" * 78)
    print("开关: CONFIG_XIP=%s  CONFIG_XIP_KERNEL=%s  → %s" % (xip, xip_k, mode))
    print("DDR: %s   FLASH: %s" % (
        "16M" if ddr16 else "32M" if ddr32 else "64M(基线)",
        cfg.get("CONFIG_FLASH_TYPE", "?")))

    # ---- 0'. 选 dtb: SDK 有 29 份, 选错等于白分析 → 先列清单, 由用户勾选
    _explicit = bool(args.dts or args.dtb)
    dtb_entries, bt_state = list_sources(image_dir, P["dtc"], f, bt_dir=bt_dir,
                                         cfg=cfg, dts_dir=dts_dir, quiet=_explicit)
    if args.list_dtb:
        return 0
    if not dtb_entries and not (isinstance(bt_state, dict) and bt_state.get("dts")):
        f.fail("source", "既没有 dts 也没有 dtb, 无可分析对象")
        return 2

    if args.dtb:
        selected = parse_dtb_sel(args.dtb, dtb_entries)
        if not selected:
            f.fail("dtb", "--dtb '%s' 没有匹配到任何 dtb" % args.dtb)
            return 2
    elif args.dts:
        # 按 dts 选: 分析该 dts 表达的内存布局, 有同名 dtb 时用它交叉核对
        dts_entries = bt_state.get("dts") if isinstance(bt_state, dict) else []
        tok = str(args.dts).strip()
        pick = None
        if tok.isdigit() and dts_entries and 1 <= int(tok) <= len(dts_entries):
            pick = dts_entries[int(tok) - 1]
        else:
            for e in (dts_entries or []):
                if os.path.basename(e[1]) == tok or e[1] == tok or e[1].startswith(tok):
                    pick = e
                    break
        if not pick:
            f.fail("dts", "--dts '%s' 没有匹配到 dts" % args.dts)
            return 2
        dts_name = os.path.basename(pick[1])
        same = dts_name[:-4] + ".dtb"
        selected = [e for e in dtb_entries if e[1] == same] or []
        args.dtsi = dtsi_from_board_dts(pick[0], dts_dir) or dtsi_from_dtb_name(same)
        print("\n选中的 dts: %s%s" % (dts_name,
                                    "" if selected else "  (image/ 下无同名 dtb, 仅按 dts 分析)"))
    else:
        # 什么都没选: 只列清单, 由用户决定分析哪一份(不自动扫全部)
        print("\n  请用 --dts <编号> 指定要分析的 dts(推荐)。")
        print("  可选: --bt <编号> 指定烧录配置(取真实 fdtcontroladdr);  --plan 出调整方案")
        print("  例如: --dts 2 --bt 4        或   --dts 2 --bt 4 --plan")
        return 0

    # 指定要校验的烧录套件
    bt_entries = (bt_state.get("entries") if isinstance(bt_state, dict) else None) or []
    if args.bt:
        tok = str(args.bt).strip()
        if tok.isdigit() and 1 <= int(tok) <= len(bt_entries):
            bt_sel = [bt_entries[int(tok) - 1][0]]
        else:
            bt_sel = [bt_entries[i][0] for i, e in enumerate(bt_entries) if e[0] == tok]
            if not bt_sel:
                bt_sel = [e[0] for e in bt_entries if e[0].startswith(tok)]
        if not bt_sel:
            f.fail("bt", "--bt '%s' 没有匹配到 config_*.txt" % args.bt)
            return 2
        print("\n选中的烧录配置: %s" % ", ".join(bt_sel))
    else:
        bt_sel = [bt_state.get("default")] if isinstance(bt_state, dict) and bt_state.get("default") else None

    multi = len(selected) > 1
    reports = []
    for dtb_path, dtb_name in selected:
        print("\n" + "#" * 78)
        print("# 检查 dtb: %s" % dtb_name)
        print("#" * 78)
        reports.append(analyze_one(dtb_path, dtb_name, args, dts_dir, image_dir,
                                   env_dir, bt_dir, cfg, P, bt_sel, bool(args.bt)))

    # ---- 汇总
    print("\n" + "=" * 78)
    print("--- 结论与问题 ---")
    for r in reports:
        if multi:
            print("\n[%s]" % r["dtb"])
        print(r["findings"].dump())
    if args.json:
        with open(args.json, "w") as fp:
            json.dump({"root": root, "layout": layout, "config": cfg,
                       "reports": [{"dtb": r["dtb"], "result": r["result"],
                                    "findings": r["findings"].items} for r in reports]},
                      fp, indent=2, ensure_ascii=False, default=str)
        print("\nJSON 已写入 %s" % args.json)
    return 1 if any(r["findings"].has_fail() for r in reports) else 0


if __name__ == "__main__":
    sys.exit(main())
