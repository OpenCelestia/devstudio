#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
日志包完整性自检 —— 拿到用户日志的第一件事，先跑这个再分析。

为什么需要：
    用户给的日志常常是截图、截断、只贴了一段、或者命令根本没执行成功。
    直接拿去分析会得出错误结论（"内核没泄漏"其实是内核那段根本没采到）。
    本脚本把"这份日志能支撑到什么层级的结论"量化出来。

用法:
    python3 mm_checklog.py board.log
    python3 mm_checklog.py dump_t0.txt dump_t1.txt     # 多个时间点
    python3 mm_checklog.py --dir ./logs/

输出:
    逐项 PASS/FAIL + 总评（能下到哪一层的结论）+ 缺失项的具体补救命令

不依赖外部工具，纯标准库。
"""

import argparse
import glob
import os
import re
import sys

__version__ = "1.4.2"

# 每一项: (key, 中文名, 判定正则, 缺失后果, 补救命令)
CHECKS = [
    ("uname", "固件版本 uname",
     r"AOS\s+\d+\.\d+\.\d+",
     "无法确认 elf 与板子是否同批，符号化结论不可信",
     "uname"),
    ("phymm", "物理内存总账 phymm",
     r"\[PHYMM\]\s*\|\s*TotalSize",
     "分不清涨的是堆/共享/DMA",
     "phymm"),
    ("free_d", "物理+堆双行 free -d",
     r"(?m)^\s*phymm\s+\d+\s+\d+\s+\d+\s*$",
     "缺一层口径，无法快速对比 phymm 与 heap",
     "free -d"),
    ("kdumpsys_mm", "内核堆概览 kdumpsys mm",
     r"\[kernel\]\s+heap\s+size\s+overview",
     "无法判断内核堆是否泄漏",
     "kdumpsys mm"),
    ("dumpsys_mm", "用户堆概览 dumpsys mm",
     r"\[AOS app\]\s+heap\s+overview|heap overview",
     "无法判断用户堆是否泄漏（最常见的一侧）",
     "dumpsys mm"),
    ("kdumpsys_blocks", "内核块明细",
     r"kernel memory info|\[kmm\] all blocks",
     "只能给总量，不能定位到函数",
     "kdumpsys trace 512"),
    ("dumpsys_blocks", "用户块明细",
     r"\[AOS app\] memory info|all blocks",
     "同上（用户侧）",
     "dumpsys trace 512"),
    ("large_mm", "大块记录 large_mm",
     r"Large Memory Statistics",
     "≥1MB 的分配完全看不见（它们不进普通块链）",
     "dumpsys large_mm 0"),
    ("shm", "共享内存 shm_info",
     r"shared mem info",
     "无法排除'只映射不释放'导致的 phymm 增长",
     "kdumpsys shm_info"),
    ("overview_tail", "mm_info 是否完整（尾部段）",
     r"heap overview",
     "输出被截断，块清单不完整",
     "改用串口工具全量保存，或 mm_parse.py --capture"),
]


def scan(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError as e:
        print("读取失败 %s: %s" % (path, e), file=sys.stderr)
        return ""


def analyze_text(text):
    res = []
    for key, name, pat, hit, fix in CHECKS:
        ok = re.search(pat, text, re.M) is not None
        res.append((key, name, ok, hit, fix))
    return res


def extract_values(text):
    """抽出可在多个时间点之间对比的关键数值"""
    v = {}
    m = re.search(r"\[PHYMM\].*?\n\s*(\d+)\s*\|\s*(\d+)\s*\|\s*(\d+)", text, re.S)
    if m:
        v["phymm_total"], v["phymm_used"], v["phymm_free"] = (
            int(m.group(1)), int(m.group(2)), int(m.group(3)))
    m = re.search(r"(?m)^\s*heap\s+(\d+)\s+(\d+)\s+(\d+)", text)
    if m:
        v["heap_total"], v["heap_used"] = int(m.group(1)), int(m.group(2))
    # 内核 / 用户 [HEAP] UsedSz：取各 banner 后第一个 HEAP 表的数据行
    for side, pat in (("kernel", r"\[kernel\]\s+heap\s+size\s+overview"),
                      ("user", r"\[AOS app\]\s+heap\s+overview")):
        seg = re.split(pat, text, maxsplit=1)
        if len(seg) < 2:
            continue
        m = re.search(r"\[HEAP\]\|.*?\n\s*\|\s*(\d+)\s*\|\s*(\d+)\s*\|\s*(\d+)",
                      seg[1], re.S)
        if m:
            v[side + "_total"] = int(m.group(1))
            v[side + "_free"] = int(m.group(2))
            v[side + "_used"] = int(m.group(3))
    v["uname"] = None
    m = re.search(r"(AOS\s+\d+\.\d+\.\d+)", text)
    if m:
        v["uname"] = m.group(1)
    return v


def verdict_grade(results, files):
    ok = {k for k, _, o, _, _ in results if o}
    need = {"phymm", "free_d", "kdumpsys_mm", "dumpsys_mm"}
    if not need.issubset(ok):
        return 0, "不足以判断是否泄漏（缺基础口径）"
    if len(files) < 2:
        return 1, "能给出当前占用构成，但【只有一个时间点，不能判泄漏】"
    has_blocks = ("kdumpsys_blocks" in ok) or ("dumpsys_blocks" in ok)
    if has_blocks:
        return 3, "可以做完整泄漏定位（分层 + 趋势 + 定位到块/函数）"
    return 2, "能判断是否泄漏、涨在哪一层，但无法定位到函数（缺块明细）"


def main():
    ap = argparse.ArgumentParser(
        description="检查 AOS 内存日志包的完整性，判断能得出什么层级的结论",
        formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    ap.add_argument("files", nargs="*", help="日志文件")
    ap.add_argument("--dir", default=None, help="扫描目录下所有 .log/.txt")
    ap.add_argument("-V", "--version", action="version", version=__version__)
    args = ap.parse_args()

    files = list(args.files)
    if args.dir:
        files += sorted(glob.glob(os.path.join(args.dir, "*.log")) +
                        glob.glob(os.path.join(args.dir, "*.txt")))
    if not files:
        ap.print_help()
        return 1

    merged = ""
    per_file = {}
    for p in files:
        t = scan(p)
        per_file[p] = extract_values(t)
        merged += "\n" + t

    results = analyze_text(merged)
    grade, summary = verdict_grade(results, files)

    print("=" * 72)
    print("日志完整性自检    文件数: %d" % len(files))
    print("=" * 72)
    for key, name, ok, hit, fix in results:
        mark = "PASS" if ok else "FAIL"
        print("[%s] %-28s %s" % (mark, name, "" if ok else "-> " + hit))
        if not ok:
            print("       补采: %s" % fix)

    print("\n" + "-" * 72)
    print("结论层级: %d/3  %s" % (grade, summary))
    print("-" * 72)

    # 固件版本一致性
    names = [v.get("uname") for v in per_file.values() if v.get("uname")]
    if names:
        uniq = set(names)
        if len(uniq) > 1:
            print("\n!! 警告：多个文件固件版本不一致 %s —— 不能跨文件比较！" % uniq)
        else:
            print("\n固件版本: %s" % names[0])
    else:
        print("\n固件版本: 未知（缺 uname），无法核对 elf 是否同批")

    # 趋势
    if len(per_file) >= 2:
        print("\n多时间点对比:")
        keys = ["phymm_used", "kernel_used", "user_used"]
        print("  %-26s " % "文件" + "  ".join("%12s" % k for k in keys))
        for p in files:
            v = per_file[p]
            print("  %-26s " % os.path.basename(p)[:26] +
                  "  ".join("%12s" % v.get(k, "-") for k in keys))
        print("\n  判读：对同一业务状态，某项持续上涨才算泄漏；")
        print("        文件之间业务状态不同（起流/断流）时不可直接比较。")
    else:
        print("\n!!! 只有 1 个时间点 —— 不能判断是否泄漏。")
        print("    请在同一业务状态下隔 5 分钟再采一次（phymm/free -d/"
              "kdumpsys mm/dumpsys mm）。")

    return 0 if grade >= 2 else 2


if __name__ == "__main__":
    sys.exit(main())
