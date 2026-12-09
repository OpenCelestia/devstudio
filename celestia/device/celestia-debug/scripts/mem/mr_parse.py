#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AOS 应用内存占用分解报告生成器 —— 输入若干份内存快照，输出 Markdown 归因报告。

与 aos-mem-leak 的区别（两者互补，不要混用）：
    aos-mem-leak 回答"内存有没有泄漏、涨在哪个分配点"；
    本脚本回答"内存吃在哪一层、哪个模块占了多少"，是**占用归因**而非泄漏定位。
    本脚本也顺带给出泄漏趋势判断，但主线是分解。

用法:
    # 目录里放好若干快照（dump_*.txt），自动判定基线与运行态
    python3 mr_parse.py --log ./memlog --elf-dir <工程>/workbench/workspace/image \
                        --out report.md

    # 显式指定文件与角色
    python3 mr_parse.py base.txt run1.txt run2.txt --baseline base.txt \
                        --elf-user user.elf --elf-aos aos.elf --out report.md

    # 只有日志没有 elf：仍能出分层报告，块级只给地址不给函数名
    python3 mr_parse.py base.txt run1.txt --out report.md

产出:
    report.md      Markdown 归因报告（分层总账 / 用户堆分解 / 内核堆分解 / 趋势 / 建议）
    report.json    机器可读的同源数据（便于二次处理）

输入要求（缺什么会降级，不会静默）:
    必需: phymm（分层总账）。只有它才能分清 phymm/heap/DMA/镜像。
    强烈建议: dumpsys mm + kdumpsys mm（两侧堆概览）。
    有则更好: dumpsys trace 512 / kdumpsys trace 512（块明细，能归因到函数）。
    基线态与运行态至少各一份；只有一份时只出"当前构成"，不出增减。

依赖: 标准库 + arm-none-eabi-{addr2line,nm}（有 elf 时才需要）。
"""

import argparse
import bisect
import collections
import glob
import json
import os
import re
import subprocess
import sys

__version__ = "1.0.2"

ADDR2LINE = "arm-none-eabi-addr2line"
NM = "arm-none-eabi-nm"

# 块明细行: 0x10a58038  used  102496   OK  0x101b36c4  (0x... <- 0x...)
RE_BLOCK = re.compile(
    r'^(?P<blk>0x[0-9a-fA-F]{8})\s+(?P<stat>used|free)\s+(?P<len>SENTL|\d+)'
    r'\s+(?P<chk>\S+)\s+(?P<caller>0x[0-9a-fA-F]+)'
    r'(?:\s+\((?P<stack>[^)]*)\))?'
)

# 分段 banner
RE_BANNER_USER = re.compile(r'\[AOS app\]\s*(?:memory info|heap overview)', re.I)
RE_BANNER_KERNEL = re.compile(r'(?:kernel memory info|\[kernel\]\s*heap\s*size\s*overview)', re.I)
RE_BANNER_LARGE = re.compile(r'Large Memory Statistics', re.I)
RE_BANNER_TASKSTAT = re.compile(r'task allocation statistic', re.I)

RE_PHYMM = re.compile(r'\[PHYMM\]\s*\|\s*TotalSize')
RE_DETAIL = re.compile(r'\[DETAIL\]')
RE_HEAP_HDR = re.compile(r'\[HEAP\]\s*\|')
RE_POOL_HDR = re.compile(r'\[POOL\]\s*\|\s*PoolSz')
RE_SHM = re.compile(r'shared mem info', re.I)
RE_UNAME = re.compile(r'(AOS\s+\d+\.\d+\.\d+[^\r\n]*)')
RE_GKMM = re.compile(r'g_kmm_head\s*=\s*(0x[0-9a-fA-F]+)')
RE_TASKROW = re.compile(r'^([A-Za-z_][\w\-]{1,20})\s+(\d+)\s+(\d+)\s+(\d+)\s*$')
RE_DELTASK = re.compile(r'Allocated by deleted task\s+(\d+)')
RE_ISR = re.compile(r'Allocated in ISR\s+(\d+)')

# 判断"这一行是数据行"：全是数字与 | 分隔
RE_NUMROW = re.compile(r'^\s*\|?\s*[\d\s|/]+\s*\|?\s*$')


def clean_line(s):
    """去掉 ANSI 转义、退格、行尾 CR"""
    s = re.sub(r'\x1b\[[0-9;]*m', '', s)
    return s.replace('\b', '').rstrip('\r\n')


def ints(s):
    return [int(x) for x in re.findall(r'\d+', s)]


# ---------------------------------------------------------------- 地址分类

def addr_side(addr):
    """地址 -> 'kernel' / 'user' / None"""
    try:
        v = int(addr, 16)
    except (ValueError, TypeError):
        return None
    if 0x80000000 <= v < 0x90000000 or 0xC0000000 <= v < 0xD0000000:
        return "kernel"
    if 0x10000000 <= v < 0x80000000:
        return "user"
    return None


# ---------------------------------------------------------------- 单文件解析

class Snapshot:
    """一份快照（一个日志文件）解析后的结构化数据"""

    def __init__(self, path):
        self.path = path
        self.name = os.path.basename(path)
        self.uname = None
        self.mtime = None
        self.phymm = {}          # total/used/free/max/shared/reserved
        self.kernel = {}         # 分项: sum/static/exheap/dma
        self.app = {}
        self.kernel_heap = {}    # total/free/used/max/maxblk/pool_used
        self.user_heap = {}
        self.user_gkmm = None    # 用户堆 g_kmm_head
        self.kernel_gkmm = None
        self.tasks = []          # [(name, prio, stack, heapalloc)]
        self.deleted_task = None
        self.isr_alloc = None
        self.large = []          # 大块记录 [{size, stack}]
        self.user_blocks = []    # [(addr, len, chk, caller, [stack])]
        self.kernel_blocks = []
        self.has_block_detail = False
        self._parse()

    # -- 解析 --
    def _parse(self):
        try:
            with open(self.path, "r", encoding="utf-8", errors="replace") as f:
                raw = f.readlines()
        except OSError as e:
            sys.stderr.write("读取失败 %s: %s\n" % (self.path, e))
            raw = []
        lines = [clean_line(l) for l in raw]

        section = None       # 'kernel' / 'user' / 'large' / 'taskstat'
        for i, ln in enumerate(lines):
            m = RE_UNAME.search(ln)
            if m and not self.uname:
                self.uname = m.group(1).strip()

            if RE_BANNER_USER.search(ln):
                section = "user"
            elif RE_BANNER_KERNEL.search(ln):
                section = "kernel"
            elif RE_BANNER_LARGE.search(ln):
                section = "large"
            elif RE_BANNER_TASKSTAT.search(ln):
                section = "taskstat"

            g = RE_GKMM.search(ln)
            if g:
                side = addr_side(g.group(1))
                if side == "user":
                    self.user_gkmm = g.group(1)
                elif side == "kernel":
                    self.kernel_gkmm = g.group(1)

            if RE_PHYMM.search(ln):
                self._read_phymm(lines, i)
            elif RE_DETAIL.search(ln) and "SharedSize" in ln:
                self._read_shared(lines, i)
            elif ln.strip().startswith("KERNEL") and "/" in ln:
                self._read_proc_row(ln, self.kernel, expect_slash=True)
            elif ln.strip().startswith("APP"):
                self._read_proc_row(ln, self.app)
            elif RE_HEAP_HDR.search(ln):
                self._read_heap_row(lines, i, section)
            elif RE_POOL_HDR.search(ln):
                self._read_pool_row(lines, i, section)
            elif RE_SHM.search(ln):
                section = "shm"

            # 块明细
            mb = RE_BLOCK.match(ln)
            if mb:
                stack = []
                if mb.group("stack"):
                    stack = [s.strip() for s in mb.group("stack").split("<-") if s.strip()]
                rec = (mb.group("blk"), mb.group("len"), mb.group("chk"),
                       mb.group("caller"), stack, mb.group("stat"))
                # 用地址区间判定属于哪一侧，比依赖 section 更稳
                side = addr_side(mb.group("blk"))
                if side == "user":
                    self.user_blocks.append(rec)
                    self.has_block_detail = True
                elif side == "kernel":
                    self.kernel_blocks.append(rec)
                    self.has_block_detail = True

            if section == "taskstat":
                mt = RE_TASKROW.match(ln.strip())
                if mt:
                    self.tasks.append((mt.group(1), int(mt.group(2)),
                                       int(mt.group(3)), int(mt.group(4))))
                md = RE_DELTASK.search(ln)
                if md:
                    self.deleted_task = int(md.group(1))
                mi = RE_ISR.search(ln)
                if mi:
                    self.isr_alloc = int(mi.group(1))

            if section == "large":
                self._read_large(ln)

    def _next_numrow(self, lines, i, need):
        for j in range(i + 1, min(i + 4, len(lines))):
            if RE_NUMROW.match(lines[j]):
                v = ints(lines[j])
                if len(v) >= need:
                    return v
        return []

    def _read_phymm(self, lines, i):
        v = self._next_numrow(lines, i, 4)
        if len(v) >= 4:
            self.phymm.update(total=v[0], used=v[1], free=v[2], max=v[3])

    def _read_shared(self, lines, i):
        v = self._next_numrow(lines, i, 2)
        if len(v) >= 2:
            self.phymm.update(shared=v[0], reserved=v[1])

    def _read_proc_row(self, ln, dst, expect_slash=False):
        body = ln.strip()
        # 切掉 NAME 部分，保留数字与 /
        body = re.sub(r'^(KERNEL|APP\d+)\s*', '', body)
        parts = [p.strip() for p in body.split('|')]
        if len(parts) < 4:
            return
        try:
            dst["sum"] = int(parts[0])
            dst["static"] = None if parts[1] in ("/", "") else int(parts[1])
            dst["exheap"] = int(parts[2])
            dst["dma"] = int(parts[3])
        except ValueError:
            pass

    def _read_heap_row(self, lines, i, section):
        v = self._next_numrow(lines, i, 5)
        if len(v) < 5:
            return
        dst = self.kernel_heap if section == "kernel" else self.user_heap
        if section not in ("kernel", "user"):
            return
        if "total" in dst:      # 每段只取第一张 HEAP 表（DMA 段是第二张）
            return
        dst.update(total=v[0], free=v[1], used=v[2], max=v[3], maxblk=v[4])

    def _read_pool_row(self, lines, i, section):
        v = self._next_numrow(lines, i, 3)
        if len(v) < 3:
            return
        dst = self.kernel_heap if section == "kernel" else self.user_heap
        if section not in ("kernel", "user"):
            return
        if "pool_used" in dst:
            return
        dst["pool_used"] = v[2]

    def _read_large(self, ln):
        m = re.search(r'(\d+)\s+bytes', ln) or re.match(r'^\s*0x[0-9a-f]+\s+(\d+)', ln)
        if m:
            self.large.append({"size": int(m.group(1)), "line": ln.strip()})

    # -- 派生属性 --
    @property
    def user_heap_used(self):
        return self.user_heap.get("used")

    def role_guess(self):
        """启发式：用户堆用量最小的判为基线"""
        return self.user_heap_used or 0


# ---------------------------------------------------------------- 符号化

class Symbols:
    """elf 符号表 + addr2line，带函数区间校验（防 .rodata 假命中）"""

    def __init__(self, elf):
        self.elf = elf
        self.table = []          # [(start, end, name)]
        self.starts = []
        self.ok = False
        if not elf or not os.path.exists(elf):
            return
        try:
            out = subprocess.run([NM, "-n", "-S", elf], capture_output=True,
                                 text=True, timeout=180).stdout
        except (OSError, subprocess.SubprocessError):
            return
        rows = []
        for line in out.splitlines():
            p = line.split()
            if len(p) < 3:
                continue
            try:
                start = int(p[0], 16)
            except ValueError:
                continue
            size, name = 0, p[2]
            if len(p) >= 4:
                try:
                    size = int(p[1], 16)
                    name = p[3]
                except ValueError:
                    size, name = 0, p[2]
            rows.append((start, start + max(size, 1), name))
        rows.sort()
        self.table = rows
        self.starts = [r[0] for r in rows]
        self.ok = bool(rows)

    def resolve(self, addr):
        """返回 (func, offset)；不在任何已知符号区间则 (None, None)"""
        if not self.ok:
            return None, None
        try:
            v = int(addr, 16)
        except (ValueError, TypeError):
            return None, None
        i = bisect.bisect_right(self.starts, v) - 1
        if i < 0:
            return None, None
        start, end, name = self.table[i]
        if v >= end:
            return None, None     # 掉进符号间隙/数据区，不猜
        return name, v - start

    def batch_source(self, addrs):
        """批量取 addr2line 的 file:line（仅用于展示，不参与区间判定）"""
        if not self.ok or not addrs:
            return {}
        try:
            out = subprocess.run([ADDR2LINE, "-f", "-C", "-e", self.elf] + list(addrs),
                                 capture_output=True, text=True, timeout=180).stdout
        except (OSError, subprocess.SubprocessError):
            return {}
        ls = out.splitlines()
        d = {}
        for i, a in enumerate(addrs):
            loc = ls[2 * i + 1] if 2 * i + 1 < len(ls) else ""
            d[a] = loc
        return d


def elf_heap_base(elf, symbol):
    """取 elf 里某符号的地址（用于与快照 g_kmm_head 比对）"""
    if not elf or not os.path.exists(elf):
        return None
    try:
        out = subprocess.run([NM, elf], capture_output=True, text=True, timeout=120).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    for line in out.splitlines():
        p = line.split()
        if len(p) >= 3 and p[2] == symbol:
            try:
                return int(p[0], 16)
            except ValueError:
                return None
    return None


# ---------------------------------------------------------------- 归因

# 通用归因桶：按"回溯栈符号特征"归类，不写死具体业务函数
def classify_group(sig_addrs, sym_user):
    """
    依据回溯栈的符号名判定块类型。sig_addrs 已去掉 malloc 包装层。
    返回 (桶名, 说明)
    """
    if not sig_addrs:
        return "堆管理/常驻", "无 Caller（region 头/首扩展块，常驻开销）"
    if _is_stack_scan_garbage(sig_addrs):
        return "未解析(地址)", "栈扫描垃圾值/无可用返回地址"

    names = []
    for a in sig_addrs:
        fn, _ = sym_user.resolve(a)
        if fn and not _is_junk_symbol(fn):
            names.append(fn)
    if not names:
        return "未解析(地址)", "缺 elf 或调用栈落入数据区"

    # 锚点 = 最近端的"非通用管道层"函数。通用层（系统调用分发、vfs 通用 ioctl、
    # 任务入口）本身不代表业务归属：`venc_create_chn <- venc_chn_dev_ioctl <-
    # vfs_ioctl <- do_syscall` 的真实归属是 venc，不是 vfs/do_syscall。
    anchor = _anchor_name(names)
    # 全文（去掉锚点重复）用于兜底匹配业务关键词
    joined = " ".join(names)

    # 线程栈：紧贴 malloc 的分配者是栈分配器
    if re.search(r'pthread_create|task_dyn_create|utask_create|osThreadCreate|'
                 r'krhino_task_dyn_create|krhino_utask_create', anchor):
        return "线程栈", "线程创建路径"
    # 内存管理中间层（近端优先，其上层可能属于任意模块）
    if re.search(r'\bak_mem\b|\bmem_pool\b|\bring_buffer\b|\brb_init\b|'
                 r'\brecovery_mem_pool\b|\bak_mem_rb_init', anchor):
        return "内存池/环缓冲", "内存管理中间层"

    # 下面按锚点判定归属。关键词一律加 \b，否则 ucli_cmd_exec 的 cmd_ 会命中 md_。
    if re.search(r'\bramfs|\blittlefs\b|\blfs_|\bfopen|\bfwrite|\bak_fs\b|'
                 r'\bFsApi|\bDriver_CreateDriver|\bFS_', anchor):
        return "文件系统缓冲", "fs 写缓冲"
    if re.search(r'\bak_ai\b|\bak_ao\b|\baenc|\badec|\bvqe\b|\bresample\b|\baudio', anchor, re.I):
        return "音频通路", "音频采集/编码缓冲"
    if re.search(r'\bNNE_|\bnna_|\bNNA_|\bnn_|\bSvp_|\bsvp_', anchor, re.I):
        return "NPU/智能分析", "神经网络/智能分析缓冲"
    if re.search(r'\bvenc|\bvpss\b|\bvi_|\bisp|\bosd\b|\bvideo|\bencode|\bv4l2_', anchor, re.I):
        return "视频/ISP/编码", "视频通路缓冲"
    if re.search(r'\bof_fdt|\bof_root|\bunflatten|\bdevice_tree', anchor, re.I):
        return "设备树/启动", "DTB 解析"
    if re.search(r'\bulog|\blog_', anchor, re.I):
        return "日志缓冲", "ulog 环形缓冲"
    if re.search(r'\brtsp|\brtp_|\bonvif|\bhttp|\bsocket|\btcp\b|\budp\b|\brecv|\bsend', anchor, re.I):
        return "网络/协议栈", "rtsp/onvif/socket 缓冲"

    # 锚点没命中时，用全文再兜一次（链路上层可能暴露归属）
    if re.search(r'\bvenc|\bvpss\b|\bisp|\bv4l2_', joined, re.I):
        return "视频/ISP/编码", "视频通路缓冲"
    if re.search(r'\bramfs|\blfs_|\bFsApi', joined):
        return "文件系统缓冲", "fs 写缓冲"
    if re.search(r'\brtsp|\bonvif', joined, re.I):
        return "网络/协议栈", "rtsp/onvif/socket 缓冲"
    return "其他", anchor


# 通用管道层：这些函数本身不代表业务归属，分类时应跳过
_PLUMBING = re.compile(
    r'^(do_syscall|sys_\w+|.*_stub|sys_init_func|_apply_tail_start|'
    r'_post_rodata_start|vfs_ioctl|vfs_write|vfs_read|ucli_cmd_exec|'
    r'cli_task\w*|osThreadEntry|aos_task\w*|.*_tail_start)$'
)

# 明显是段边界/数据符号的"伪函数名"，addr2line 常把它们当兜底返回
_JUNK = re.compile(r'^(_apply_tail_start|_post_\w+_start|__\w+_end|'
                   r'.*_tail_start|s_lib_ver\.c)$')


def _is_junk_symbol(name):
    return bool(_JUNK.match(name))


def _is_stack_scan_garbage(addrs):
    """栈扫描常把寄存器/指令字当成返回地址。
    形如 0xe12fff33 / 0xe59f31b4 的是 ARM 指令编码，不是合法代码地址。"""
    legit = 0
    for a in addrs:
        try:
            v = int(a, 16)
        except (ValueError, TypeError):
            continue
        # 合法代码地址：内核 0x80xxxxxx / 0xCxxxxxxx，用户 0x10xxxxxx
        if 0x80000000 <= v < 0x90000000 or 0xC0000000 <= v < 0xD0000000 \
                or 0x10000000 <= v < 0x80000000:
            legit += 1
    return legit == 0


def _anchor_name(names):
    """从调用链里挑第一个非通用管道层的函数名；全命中则退回第一个"""
    for n in names:
        if not _PLUMBING.match(n):
            return n
    return names[0] if names else ""


_EMPTY_SYM = Symbols(None)     # 无 elf 时的占位符号表（resolve 恒返回 (None, None)）


def build_report(snaps, baseline, elf_user_path, elf_aos_path, title):
    """生成报告数据 + Markdown 文本"""
    sym_user = Symbols(elf_user_path)
    sym_aos = Symbols(elf_aos_path)

    # elf <-> 固件 一致性校验
    elf_check = []
    if elf_user_path:
        base = elf_heap_base(elf_user_path, "_app_heap_start")
        if base is not None:
            ref = baseline.user_gkmm or (snaps[0].user_gkmm if snaps else None)
            if ref:
                ok = (int(ref, 16) == base)
                elf_check.append(("用户 elf", elf_user_path, hex(base), ref, ok))
    if elf_aos_path:
        base = elf_heap_base(elf_aos_path, "_heap_start")
        if base is not None:
            ref = baseline.kernel_gkmm or (snaps[0].kernel_gkmm if snaps else None)
            if ref:
                ok = (int(ref, 16) == base)
                elf_check.append(("内核 elf", elf_aos_path, hex(base), ref, ok))

    md = []
    W = md.append

    W("# %s" % title)
    W("")
    W("> 由 `aos-mem-report/mr_parse.py` v%s 自动生成于 %s" % (__version__, _nowstr()))
    W("")

    # ---- 数据源 ----
    W("## 〇、数据源")
    W("")
    W("| 角色 | 文件 | 固件版本 | 用户堆 Used | 块明细 |")
    W("|---|---|---|---:|---|")
    for s in [baseline] + snaps:
        role = "基线" if s is baseline else "运行态"
        used = s.user_heap_used
        W("| %s | `%s` | %s | %s | %s |" % (
            role, s.name, (s.uname or "未知")[:46],
            "{:,}".format(used) if used is not None else "-",
            "有" if s.has_block_detail else "无"))
    W("")
    if elf_check:
        W("**elf 一致性校验**（`_app_heap_start` / `_heap_start` 必须等于快照的 `g_kmm_head`）：")
        W("")
        W("| elf | 路径 | elf 堆基址 | 快照 g_kmm_head | 结论 |")
        W("|---|---|---|---|---|")
        for kind, path, a, b, ok in elf_check:
            W("| %s | `%s` | %s | %s | %s |" % (
                kind, os.path.basename(path), a, b, "✅ 匹配" if ok else "❌ **不匹配，符号不可信**"))
        W("")
        if not all(x[4] for x in elf_check):
            W("> ⚠️ elf 与固件不同批，下文函数名和行号仅作方向参考，函数归属可能错位。")
            W("")
    elif elf_user_path or elf_aos_path:
        W("> ⚠️ 无法校验 elf 与固件的堆基址（日志缺 `g_kmm_head` 行或 elf 缺符号）。")
        W("")

    # ---- 分层总账 ----
    md.extend(_section_layered(baseline, snaps))

    # ---- 用户堆分解 ----
    md.extend(_section_user_breakdown(snaps, sym_user, elf_check))

    # ---- 内核堆分解 ----
    md.extend(_section_kernel_breakdown(snaps, sym_aos))

    # ---- 趋势 ----
    md.extend(_section_trend(baseline, snaps))

    # ---- 建议 ----
    md.extend(_section_advice(snaps, sym_user))

    return "\n".join(md), vec_json(baseline, snaps)


def _nowstr():
    import time
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _fmt(n):
    return "{:,}".format(int(n)) if isinstance(n, (int, float)) else ("-" if n is None else str(n))


def _mb(n):
    return "%.2fMB" % (n / 1024.0 / 1024.0) if isinstance(n, (int, float)) else "-"


def _section_layered(baseline, snaps):
    out = []
    W = out.append
    run = snaps[-1] if snaps else None     # 用最后一份运行态做总账
    W("## 一、分层总账")
    W("")
    if run is None:
        W("> 只有基线，没有运行态快照，无法给出业务增量。")
        W("")
        return out

    b, r = baseline, run
    keys = [
        ("phymm UsedSize", b.phymm.get("used"), r.phymm.get("used"), "物理内存总占用"),
        ("phymm FreeSize", b.phymm.get("free"), r.phymm.get("free"), "剩余可用"),
        ("reserved", b.phymm.get("reserved"), r.phymm.get("reserved"), "预留区（DTB/镜像/媒体 ion）"),
        ("shared", b.phymm.get("shared"), r.phymm.get("shared"), "共享内存"),
        ("KERNEL ExHeap", b.kernel.get("exheap"), r.kernel.get("exheap"), "内核堆扩展"),
        ("KERNEL DMA", b.kernel.get("dma"), r.kernel.get("dma"), "内核 DMA 预留"),
        ("APP Static", b.app.get("static"), r.app.get("static"), "应用镜像 code/data/bss"),
        ("APP ExHeap", b.app.get("exheap"), r.app.get("exheap"), "应用堆扩展"),
        ("APP DMA", b.app.get("dma"), r.app.get("dma"), "应用 DMA"),
        ("内核堆 Used", b.kernel_heap.get("used"), r.kernel_heap.get("used"), "内核堆实际使用"),
        ("用户堆 Used", b.user_heap.get("used"), r.user_heap.get("used"), "应用堆实际使用"),
        ("用户堆 Total", b.user_heap.get("total"), r.user_heap.get("total"), "堆 region 总量"),
    ]
    W("| 指标 | 基线 | 运行态 | 增量 | 说明 |")
    W("|---|---:|---:|---:|---|")
    for label, bv, rv, desc in keys:
        delta = (rv - bv) if isinstance(bv, int) and isinstance(rv, int) else None
        if delta is None:
            ds = "-"
        elif delta > 0:
            ds = "+{:,}".format(delta)
        else:
            ds = "{:,}".format(delta)
        W("| %s | %s | %s | %s | %s |" % (label, _fmt(bv), _fmt(rv), ds, desc))
    W("")

    # 一句话结论
    pu_b, pu_r = b.phymm.get("used"), r.phymm.get("used")
    if isinstance(pu_b, int) and isinstance(pu_r, int):
        delta = pu_r - pu_b
        # phymm 增量的构成 = 内核堆扩展 + 应用堆扩展 + 应用镜像；三项之和应与总增量一致
        parts = []
        for label, src, srcb, field in (
                ("应用堆扩展", r.app, b.app, "exheap"),
                ("应用镜像", r.app, b.app, "static"),
                ("内核堆扩展", r.kernel, b.kernel, "exheap"),
                ("内核 DMA", r.kernel, b.kernel, "dma")):
            dv, db = src.get(field), srcb.get(field)
            if isinstance(dv, int) and isinstance(db, int) and dv != db:
                parts.append((label, dv - db))
        parts.sort(key=lambda x: -abs(x[1]))
        W("**一句话结论**：业务接入使物理内存增加 **%s**（%s），构成：%s。" % (
            _mb(delta), _fmt(delta) + " B",
            "、".join("%s %s" % (n, _mb(v)) for n, v in parts) or "无显著增量"))
        W("")
        # 与堆实际使用量对照（扩展量 ≥ 实际使用量，差值即堆内空闲）
        uh = r.user_heap.get("used")
        if isinstance(uh, int):
            W("> 分解口径：`phymm UsedSize` 的增量由「堆 region 扩展量 + 镜像」构成，")
            W("> 而应用堆**实际使用**为 %s（%s），两者之差是堆扩展后尚未用掉的空闲。" % (
                _mb(uh), _fmt(uh)))
            W("")
        reserved = r.phymm.get("reserved")
        if reserved:
            W("> 口径提醒：phymm UsedSize 含 reserved（%s 恒定），业务增量按 UsedSize 差值算。" % _mb(reserved))
            W("")
    return out


def _group_user_blocks(blocks, sym):
    """把用户块按回溯签名分组，并归因到桶"""
    groups = collections.OrderedDict()
    for blk, ln, chk, caller, stack, _stat in blocks:
        n = int(ln)
        # 回溯里第一项通常就是 Caller 本体（malloc 包装返回点），跳过它看真实的分配者。
        # trace 512 只给 >512B 的块打印回溯，小块的 stack 为空 —— 此时退回用 Caller
        # 地址本身归因（Caller 列始终存在），避免整批小块掉进"未解析"。
        if len(stack) > 1:
            sig = stack[1:]
        elif caller and caller.lower() not in ("0x0", "0x00000000"):
            sig = [caller]
        else:
            sig = []
        key = " <- ".join(sig[:4]) if sig else "(无回溯)"
        g = groups.setdefault(key, {"count": 0, "bytes": 0, "sizes": collections.Counter(),
                                    "sig": sig, "chk_bad": 0})
        g["count"] += 1
        g["bytes"] += n
        g["sizes"][n] += 1
        if chk != "OK":
            g["chk_bad"] += 1
    # 归因
    for key, g in groups.items():
        bucket, why = classify_group(g["sig"], sym)
        # 符号化调用链（取前4层可解析的）
        chain = []
        for a in g["sig"][:4]:
            fn, off = sym.resolve(a)
            chain.append("%s+0x%x" % (fn, off) if fn else a)
        g["bucket"] = bucket
        g["why"] = why
        g["chain"] = " <- ".join(chain)
    return groups


def _section_user_breakdown(snaps, sym, elf_check):
    out = []
    W = out.append
    W("## 二、用户堆分解")
    W("")
    run = None
    for s in snaps:
        if [b for b in s.user_blocks if b[5] == "used" and b[1] != "SENTL"]:
            run = s
            break
    if run is None:
        # 运行态确实没有可用块行：要么没采 trace，要么日志被截断
        avail = any(s.user_heap.get("used") for s in snaps)
        W("> 运行态快照**没有可用的用户块明细**，无法分解到模块。")
        if avail:
            W("> 但第一章有「用户堆 Used」总量 —— 只能给总量，给不出构成。")
        W("> 补采：板子上执行 `dumpsys trace 512`（块级归因必需），重新采集。")
        W("> （只有 `dumpsys mm` 堆概览时，能看到总量但看不到「是谁占的」。）")
        W("")
        return out

    blocks = [b for b in run.user_blocks if b[5] == "used" and b[1] != "SENTL"]
    total = sum(int(b[1]) for b in blocks)
    W("基于 `%s` 的块明细：**%d 块，合计 %s**。" % (run.name, len(blocks), _fmt(total)))
    W("")

    groups = _group_user_blocks(blocks, sym)

    # 桶级汇总
    bucket_sum = collections.defaultdict(lambda: [0, 0])
    for key, g in groups.items():
        bucket_sum[g["bucket"]][0] += g["count"]
        bucket_sum[g["bucket"]][1] += g["bytes"]
    W("### 2.1 按类型汇总")
    W("")
    W("| 类型 | 块数 | 字节 | 占比 |")
    W("|---|---:|---:|---:|")
    for bucket, (c, by) in sorted(bucket_sum.items(), key=lambda x: -x[1][1]):
        W("| %s | %d | %s | %.1f%% |" % (bucket, c, _fmt(by), by * 100.0 / total if total else 0))
    W("| **合计** | **%d** | **%s** | 100%% |" % (len(blocks), _fmt(total)))
    W("")

    # 热点签名 Top-N
    W("### 2.2 热点分配点（按回溯签名，Top 15）")
    W("")
    if not sym.ok:
        W("> 未提供用户 elf，只能给出地址链，无法符号化为函数名。")
        W("")
    W("| 字节 | 块数 | 类型 | 回溯（分配者链） |")
    W("|---:|---:|---|---|")
    top = sorted(groups.items(), key=lambda x: -x[1]["bytes"])[:15]
    for key, g in top:
        sizes = g["sizes"]
        sdesc = ", ".join("%s×%d" % (_fmt(k), v) for k, v in
                          sorted(sizes.items(), reverse=True)[:2])
        W("| %s | %d | %s | `%s` |" % (
            _fmt(g["bytes"]), g["count"], g["bucket"],
            g["chain"] if sym.ok else key))
    W("")

    # 大块单独点名（>= 64KB），这是优化重点
    big = [b for b in blocks if int(b[1]) >= 65536]
    if big:
        W("### 2.3 大块明细（单块 ≥ 64KB，优化重点）")
        W("")
        bigby = collections.Counter(int(b[1]) for b in big)
        W("单块尺寸分布：" + "，".join("%s×%d" % (_fmt(k), v)
                                  for k, v in sorted(bigby.items(), reverse=True)))
        W("")
        W("| 块地址 | 大小 | 分配者链 |")
        W("|---|---:|---|")
        for blk, ln, chk, caller, stack, _stat in sorted(big, key=lambda x: -int(x[1]))[:15]:
            sig = stack[1:] if len(stack) > 1 else []
            chain = []
            for a in sig[:4]:
                fn, off = sym.resolve(a)
                chain.append("%s+0x%x" % (fn, off) if fn else a)
            W("| `%s` | %s | `%s` |" % (blk, _fmt(int(ln)), " <- ".join(chain) if chain else "(无回溯)"))
        W("")

    # 尺寸分档
    W("### 2.4 尺寸分档")
    W("")
    bands = [("≥256KB", 262144), ("64K–256K", 65536), ("16K–64K", 16384),
             ("4K–16K", 4096), ("512B–4K", 512), ("<512B", 0)]
    agg = collections.OrderedDict((n, [0, 0]) for n, _ in bands)
    for b in blocks:
        n = int(b[1])
        for name, lo in bands:
            if n >= lo:
                agg[name][0] += 1
                agg[name][1] += n
                break
    W("| 尺寸档 | 块数 | 字节 | 占比 |")
    W("|---|---:|---:|---:|")
    for name, (c, by) in agg.items():
        if c == 0:
            continue
        W("| %s | %d | %s | %.1f%% |" % (name, c, _fmt(by), by * 100.0 / total if total else 0))
    W("")
    return out




def _section_kernel_breakdown(snaps, sym):
    out = []
    W = out.append
    run = None
    for s in snaps:
        if [b for b in s.kernel_blocks if b[5] == "used" and b[1] != "SENTL"]:
            run = s
            break
    W("## 三、内核堆分解")
    W("")
    if run is None:
        W("> 运行态快照没有内核块明细（缺 `kdumpsys trace 512`）。")
        W("> 若第一章「内核堆 Used」增量明显，值得补采 `kdumpsys trace 512` 定位。")
        W("")
    else:
        blocks = [b for b in run.kernel_blocks if b[5] == "used" and b[1] != "SENTL"]
        total = sum(int(b[1]) for b in blocks)
        W("基于 `%s`：**%d 块，合计 %s**。" % (run.name, len(blocks), _fmt(total)))
        W("")
        groups = _group_user_blocks(blocks, sym)
        bucket_sum = collections.defaultdict(lambda: [0, 0])
        for g in groups.values():
            bucket_sum[g["bucket"]][0] += g["count"]
            bucket_sum[g["bucket"]][1] += g["bytes"]
        W("| 类型 | 块数 | 字节 | 占比 |")
        W("|---|---:|---:|---:|")
        for bucket, (c, by) in sorted(bucket_sum.items(), key=lambda x: -x[1][1]):
            W("| %s | %d | %s | %.1f%% |" % (bucket, c, _fmt(by), by * 100.0 / total if total else 0))
        W("")
        W("| 字节 | 块数 | 类型 | 回溯 |")
        W("|---:|---:|---|---|")
        for key, g in sorted(groups.items(), key=lambda x: -x[1]["bytes"])[:10]:
            W("| %s | %d | %s | `%s` |" % (_fmt(g["bytes"]), g["count"], g["bucket"],
                                         g["chain"] if sym.ok else key))
        W("")

    # 任务级统计（仅内核有）
    if run and run.tasks:
        W("### 3.1 内核任务堆占用（按任务名）")
        W("")
        W("| 任务 | 优先级 | 栈 | HeapAllocSize |")
        W("|---|---:|---:|---:|")
        for name, prio, stack, heap in sorted(run.tasks, key=lambda x: -x[3]):
            W("| %s | %d | %d | %s |" % (name, prio, stack, _fmt(heap)))
        if run.deleted_task:
            W("")
            W("> ⚠️ `Allocated by deleted task` = %s：已退出任务残留块。" % _fmt(run.deleted_task))
            W("> 若多次采样该值**持续增长**才是泄漏；恒定则为一次性残留。见第五章趋势。")
        W("")
    return out


def _section_trend(baseline, snaps):
    out = []
    W = out.append
    W("## 四、趋势与泄漏判断")
    W("")
    if len(snaps) < 2:
        W("> 只有 %d 份运行态快照，无法判断趋势。" % len(snaps))
        W("> 若需判泄漏，在同一业务状态下隔 5 分钟再采 1~2 次。" % ())
        W("")
        return out
    W("| 快照 | phymm Used | 用户堆 Used | 内核堆 Used | 用户 POOL | 内核 POOL |")
    W("|---|---:|---:|---:|---:|---:|")
    rows = []
    for s in snaps:
        row = (s.name, s.phymm.get("used"), s.user_heap.get("used"),
               s.kernel_heap.get("used"), s.user_heap.get("pool_used"),
               s.kernel_heap.get("pool_used"))
        rows.append(row)
        W("| %s | %s | %s | %s | %s | %s |" % tuple(
            _fmt(x) if i else x for i, x in enumerate(row)))
    W("")

    def trend(idx, label):
        vals = [r[idx] for r in rows if isinstance(r[idx], int)]
        if len(vals) < 2:
            return None
        return vals[-1] - vals[0]

    ph = trend(1, "phymm")
    us = trend(2, "user")
    ke = trend(3, "kernel")
    verdict = []
    if ph is not None:
        span = max(1, len(rows))
        if ph <= 4096:
            verdict.append("phymm UsedSize 在采样窗口内基本不变（%+d B），**无泄漏**。" % ph)
        elif ph > 65536:
            verdict.append("phymm UsedSize 增长 **%+d B**，需进一步定位。" % ph)
        else:
            verdict.append("phymm UsedSize 小幅波动 **%+d B**，在噪声范围内。" % ph)
    if us is not None and abs(us) < 32768:
        verdict.append("用户堆稳定（%+d B）。" % us)
    if ke is not None and abs(ke) < 32768:
        verdict.append("内核堆稳定（%+d B）。" % ke)
    W("**判断**：" + "".join(verdict) if verdict else "**判断**：数据不足。")
    W("")
    W("> 判读纪律：只认 `UsedSz`，不认 `TotalSz`（TotalSz 随 1MB 扩展跳变）；")
    W("> 跨业务状态（起流/断流）的快照不可直接比大小。")
    W("")
    return out


def _section_advice(snaps, sym=_EMPTY_SYM):
    out = []
    W = out.append
    W("## 五、优化建议")
    W("")
    run = None
    for s in snaps:
        # 必须是"过滤后仍有 used 块"，否则缺明细的文件会挡住后面有明细的
        if [b for b in s.user_blocks if b[5] == "used" and b[1] != "SENTL"]:
            run = s
            break
    if run is None:
        W("> 缺块明细，无法给针对性建议。先补采 `dumpsys trace 512`。")
        W("")
        return out

    blocks = [b for b in run.user_blocks if b[5] == "used" and b[1] != "SENTL"]
    total = sum(int(b[1]) for b in blocks)
    big = [b for b in blocks if int(b[1]) >= 65536]
    big_bytes = sum(int(b[1]) for b in big)
    big_ratio = big_bytes * 100.0 / total if total else 0

    W("按收益从高到低（**均为待验证假设，不是结论**）：")
    W("")
    n = 1
    if big and big_ratio > 50:
        W("%d. **固定大缓冲**（≥64KB 的块）占用户堆 **%.1f%%**（%s）。" % (
            n, big_ratio, _mb(big_bytes)))
        W("   优先核查这些缓冲的尺寸宏是否远超实际需求（单帧/单包最大值）。")
        W("   思路：先用 `dumpsys large_mm 0` 和本报告 2.3 节定位宏名，再评估缩小后的余量。")
        W("   ⚠️ 缓冲是「最大帧保护」，缩小需验证峰值场景，不可只按平均值砍。")
        W("")
        n += 1
    # 线程栈：复用归类结果（按回溯栈地址解析后判断），不能直接拿地址串去匹配函数名
    groups = _group_user_blocks(blocks, sym)
    thread_bytes = sum(g["bytes"] for g in groups.values() if g["bucket"] == "线程栈")
    threads = [b for b in blocks
               if any((sym.resolve(a)[0] or "") and
                      ("thread_create" in (sym.resolve(a)[0] or "") or
                       "task_dyn_create" in (sym.resolve(a)[0] or ""))
                      for a in b[4])]
    if threads:
        tb = thread_bytes
        W("%d. **线程栈** %d 个，合计 **%s**。" % (n, len(threads), _mb(tb)))
        W("   收缩纪律：实际用量 = `UStack − UMinFreesize`（不是 MinFree 本身），")
        W("   收缩后余量 ≥ 2.7× 实测峰值，且必须上板逐个验证不溢出。")
        W("")
        n += 1
    W("%d. 其余为业务必需的最小开销（管理块、协议栈小分配），通常无优化油水。" % n)
    W("")
    W("> 纪律：本报告只给**方向**；每一项改动都必须上板跑全业务回归，用自归一指标")
    W("> （堆 UsedSz、phymm 分项、POOL UsedSz）前后对比，不能凭估算定稿。")
    W("")
    return out


def vec_json(baseline, snaps):
    """机器可读的同源数据"""
    def snap_d(s):
        return {
            "file": s.name, "uname": s.uname,
            "phymm": s.phymm, "kernel": s.kernel, "app": s.app,
            "kernel_heap": s.kernel_heap, "user_heap": s.user_heap,
            "user_gkmm": s.user_gkmm, "kernel_gkmm": s.kernel_gkmm,
            "tasks": [{"name": t[0], "prio": t[1], "stack": t[2], "heapalloc": t[3]}
                      for t in s.tasks],
            "deleted_task": s.deleted_task,
            "has_block_detail": s.has_block_detail,
            "user_block_count": len(s.user_blocks),
            "kernel_block_count": len(s.kernel_blocks),
        }
    return {
        "version": __version__,
        "baseline": snap_d(baseline),
        "runs": [snap_d(s) for s in snaps],
    }


# ---------------------------------------------------------------- 入口

# 采集产出的辅助文件，不是内存快照，扫描目录时要排除
_NON_SNAPSHOT = re.compile(r'^(meta\.txt|summary\.csv|collect\.log|plan\.used\.json|'
                           r'report\.md|report\.json)$', re.I)


def load_dir(path):
    files = sorted(glob.glob(os.path.join(path, "*.txt")))
    if not files:
        files = sorted(glob.glob(os.path.join(path, "*.log")))
    return [f for f in files if not _NON_SNAPSHOT.match(os.path.basename(f))]


def main():
    ap = argparse.ArgumentParser(
        description="AOS 应用内存占用分解报告生成器",
        formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    ap.add_argument("files", nargs="*", help="日志文件（基线 + 运行态）")
    ap.add_argument("--log", default=None, help="包含 dump_*.txt 的目录")
    ap.add_argument("--baseline", default=None, help="显式指定基线文件")
    ap.add_argument("--elf-user", default=None, help="用户态 user.elf（未 strip）")
    ap.add_argument("--elf-aos", default=None, help="内核态 aos.elf（未 strip）")
    ap.add_argument("--elf-dir", default=None,
                    help="自动在该目录找 user.elf / aos.elf")
    ap.add_argument("--out", default=None, help="输出 Markdown 路径")
    ap.add_argument("--json", default=None, help="同时输出 JSON 路径")
    ap.add_argument("--title", default="AOS 应用内存占用分解报告")
    ap.add_argument("-V", "--version", action="version", version=__version__)
    args = ap.parse_args()

    files = list(args.files)
    if args.log:
        files += load_dir(args.log)
    if not files:
        ap.print_help()
        return 1

    for f in files:
        if not os.path.exists(f):
            sys.stderr.write("文件不存在: %s\n" % f)
            return 1

    # elf 自动发现
    elf_user, elf_aos = args.elf_user, args.elf_aos
    if args.elf_dir:
        cu = os.path.join(args.elf_dir, "user.elf")
        ca = os.path.join(args.elf_dir, "aos.elf")
        elf_user = elf_user or (cu if os.path.exists(cu) else None)
        elf_aos = elf_aos or (ca if os.path.exists(ca) else None)

    snaps_all = [Snapshot(f) for f in files]

    # 角色判定：用户堆 Used 最小者 = 基线
    if args.baseline:
        baseline = next((s for s in snaps_all if os.path.abspath(s.path) ==
                         os.path.abspath(args.baseline)), None)
        if baseline is None:
            sys.stderr.write("--baseline 指定的文件不在输入里\n")
            return 1
        runs = [s for s in snaps_all if s is not baseline]
    else:
        baseline = min(snaps_all, key=lambda s: s.role_guess())
        runs = [s for s in snaps_all if s is not baseline]

    for s in snaps_all:
        if not s.phymm.get("total"):
            sys.stderr.write("⚠️ %s 缺 phymm 数据，分层总账会不完整\n" % s.name)

    md, js = build_report(runs, baseline, elf_user, elf_aos, args.title)

    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(md + "\n")
        print("报告已写入: %s" % args.out)
    else:
        print(md)

    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(js, f, ensure_ascii=False, indent=2)
        print("JSON 已写入: %s" % args.json)

    return 0


if __name__ == "__main__":
    sys.exit(main())
