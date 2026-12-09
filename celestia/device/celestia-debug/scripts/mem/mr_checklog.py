#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
日志充分性自检 —— 判断用户给的日志够不够出一份"应用内存占用分解报告"。

与 aos-mem-leak/mm_checklog 的区别：
    那个判"能不能定位泄漏"；本脚本判"能不能出占用分解"。
    占用分解的硬前提是**有两个状态**：业务起来前 与 业务起来后。
    只有业务后、没有业务前 → 只能给"当前构成"，给不出"业务吃了多少"。

用法:
    python3 mr_checklog.py dump_base.txt dump_run1.txt dump_run2.txt
    python3 mr_checklog.py --dir ./memlog

输出:
    逐项 PASS/FAIL + 分状态归属 + 结论层级(0~4) + 缺什么怎么补
退出码: 0 = 够出完整报告(层级≥3)；2 = 不够(层级≤2)

不依赖外部工具，纯标准库。
"""

import argparse
import glob
import os
import re
import sys

__version__ = "1.0.2"

# 单份快照里应有的要素: (key, 名称, 正则, 缺失后果, 补救命令)
ITEMS = [
    ("uname", "固件版本", r"AOS\s+\d+\.\d+\.\d+",
     "无法核对 elf 是否同批，符号化不可信", "uname"),
    ("phymm", "物理内存总账", r"\[PHYMM\]\s*\|\s*TotalSize",
     "分不清 phymm/堆/DMA/镜像，总账做不出", "phymm"),
    ("phymm_detail", "phymm 分进程明细", r"(?ms)^KERNEL\b.*?^APP\d",
     "缺 KERNEL/APP 的镜像/堆/DMA 分项", "phymm"),
    ("free_d", "free -d 双行", r"(?m)^\s*phymm\s+\d+\s+\d+\s+\d+",
     "缺一层快速口径", "free -d"),
    ("kdumpsys_mm", "内核堆概览", r"\[kernel\]\s+heap\s+size\s+overview",
     "内核堆用量/任务统计缺失", "kdumpsys mm"),
    ("dumpsys_mm", "用户堆概览", r"\[AOS app\]\s+heap\s+overview",
     "用户堆用量缺失（报告主线）", "dumpsys mm"),
    ("user_blocks", "用户块明细", r"\[AOS app\]\s+memory info",
     "用户堆无法分解到模块（只能给总量）", "dumpsys trace 512"),
    ("kernel_blocks", "内核块明细", r"kernel memory info",
     "内核堆无法分解到模块", "kdumpsys trace 512"),
    ("large_mm", "大块记录", r"Large Memory Statistics",
     "≥1MB 大块看不见", "dumpsys large_mm 0"),
]

# 判定"业务是否在跑"的间接信号（日志里出现业务日志即算运行态）
RE_BUSINESS_HINT = re.compile(
    r'rtsp_stream_thread|ak_rtsp_demo|VENC\]|onvif|ak_ai_demo|'
    r'\bmain_thread\b|Application\]\[', re.I)


def scan(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError as e:
        sys.stderr.write("读取失败 %s: %s\n" % (path, e))
        return ""


def extract(text):
    v = {}
    m = re.search(r"\[PHYMM\].*?\n\s*(\d+)\s*\|\s*(\d+)\s*\|\s*(\d+)", text, re.S)
    if m:
        v["phymm_total"], v["phymm_used"], v["phymm_free"] = map(int, m.groups())
    m = re.search(r"(AOS\s+\d+\.\d+\.\d+)", text)
    if m:
        v["uname"] = m.group(1)
    for side, pat in (("kernel", r"\[kernel\]\s+heap\s+size\s+overview"),
                      ("user", r"\[AOS app\]\s+heap\s+overview")):
        seg = re.split(pat, text, maxsplit=1)
        if len(seg) < 2:
            continue
        m = re.search(r"\[HEAP\]\|.*?\n\s*\|\s*(\d+)\s*\|\s*(\d+)\s*\|\s*(\d+)", seg[1], re.S)
        if m:
            v[side + "_total"] = int(m.group(1))
            v[side + "_used"] = int(m.group(3))
    v["has_business_log"] = bool(RE_BUSINESS_HINT.search(text))
    return v


def main():
    ap = argparse.ArgumentParser(
        description="检查日志是否够出一份应用内存占用分解报告",
        formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    ap.add_argument("files", nargs="*", help="日志文件（可多个）")
    ap.add_argument("--dir", default=None, help="扫描目录下所有 .txt/.log")
    ap.add_argument("-V", "--version", action="version", version=__version__)
    args = ap.parse_args()

    files = list(args.files)
    if args.dir:
        files += sorted(glob.glob(os.path.join(args.dir, "*.txt")) +
                        glob.glob(os.path.join(args.dir, "*.log")))
    files = [f for f in files if os.path.exists(f)]
    if not files:
        ap.print_help()
        return 2

    print("=" * 74)
    print("日志充分性自检   文件数: %d" % len(files))
    print("=" * 74)

    per_file = {p: extract(scan(p)) for p in files}
    merged = "\n".join(scan(p) for p in files)

    # 各要素是否有（合并判断）
    present = {k: (re.search(pat, merged, re.M) is not None)
               for k, _, pat, _, _ in ITEMS}
    # 选一份"要素最全"的文件作为主检对象（用户常把不同命令分文件放）
    best = max(files, key=lambda p: sum(
        re.search(pat, scan(p), re.M) is not None for _, _, pat, _, _ in ITEMS))
    best_txt = scan(best)

    for k, name, pat, hit, fix in ITEMS:
        ok = re.search(pat, best_txt, re.M) is not None
        mark = "PASS" if ok else "FAIL"
        print("[%s] %-14s %s" % (mark, name, "" if ok else "-> " + hit))
        if not ok:
            print("       补采: %s" % fix)

    # ---- 状态归属：业务前 vs 业务后 ----
    print("\n" + "-" * 74)
    print("状态归属（占用报告的关键）:")
    runs = []       # (file, phymm_used, has_business_log)
    for p in files:
        v = per_file[p]
        runs.append((p, v.get("phymm_used"), v.get("has_business_log")))
    running = [r for r in runs if r[2]]
    idle = [r for r in runs if not r[2]]

    for p, used, biz in runs:
        tag = "运行态(有业务日志)" if biz else "疑似基线(无业务日志)"
        print("  %-30s %-16s phymm_used=%s" % (
            os.path.basename(p)[:30], tag,
            "{:,}".format(used) if used else "-"))

    # ---- 结论层级 ----
    # 0: 缺基础口径  1: 只有单状态  2: 有前后但缺块明细  3: 完整  4: 完整+多轮稳定
    base_ok = bool(idle) and present["phymm"]
    run_ok = bool(running) and present["phymm"]
    has_blocks = present["user_blocks"] or present["kernel_blocks"]

    print("\n" + "-" * 74)
    if not present["phymm"]:
        grade, summary = 0, "缺 phymm，连总账都做不了"
    elif not (base_ok and run_ok):
        if len(files) == 1:
            grade = 1
            summary = "只有 1 份快照 —— 能给'当前构成'，给不出'业务吃了多少'"
        elif not idle:
            grade = 1
            summary = "没识别到'业务起来前'的基线 —— 只能给运行态构成，无法算增量"
        else:
            grade = 1
            summary = "只有基线、没有运行态（或运行态无 phymm）"
    elif not has_blocks:
        grade, summary = 2, "有业务前后两份，能给分层总账，但缺块明细，无法分解到模块"
    elif len(running) < 2:
        grade, summary = 3, "可出完整分解报告（分层+模块），但只有 1 份运行态，趋势/泄漏判断弱"
    else:
        grade, summary = 4, "可出完整分解报告，且有多份运行态可判趋势"

    print("结论层级: %d/4  %s" % (grade, summary))
    print("-" * 74)

    # 固件一致性
    names = {v["uname"] for v in per_file.values() if v.get("uname")}
    if len(names) > 1:
        print("\n!! 警告：多份日志固件版本不一致 %s —— 跨版本的数字不能直接相减！" % names)
    elif names:
        print("\n固件版本: %s" % names.pop())
    else:
        print("\n固件版本: 未知（缺 uname），无法核对 elf")

    # 补救指引
    if grade < 3:
        print("\n补什么、怎么补：")
        if not idle:
            print("  · 缺『业务起来前』基线：重启板子，先别起业务，采一次：")
            print("      phymm; free -d; kdumpsys mm; dumpsys mm; dumpsys trace 512; kdumpsys trace 512")
        if not running:
            print("  · 缺『业务稳定后』快照：把业务跑起来，稳定后采同样的命令组合")
        if not has_blocks:
            print("  · 缺块明细：补 dumpsys trace 512 和 kdumpsys trace 512（块级归因必需）")
        print("  · 若不方便自己采，可让我直接连板主导采集（见 SKILL.md 场景 C）。")

    return 0 if grade >= 3 else 2


if __name__ == "__main__":
    sys.exit(main())
