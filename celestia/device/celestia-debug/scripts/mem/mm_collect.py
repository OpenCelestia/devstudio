#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
模式 A：连 MCP 自动上板采集一整套内存证据，落成可直接分析的日志包。

为什么需要：
    "上板测试"要跑的命令有十来条、每条输出几百行，手工边发边存很容易漏、
    容易被提示符截断、还会把历史日志混进来。本脚本一次跑完并分文件存放。

用法:
    # 采一次快照（最常用）
    python3 mm_collect.py --out ./memlog

    # 采趋势：业务稳定后每 60 秒采一次，共 5 次
    python3 mm_collect.py --out ./memlog --rounds 5 --interval 60

    # 只采关键几项（快，含 large_mm —— ≥1MB 泄漏可直接定位到函数）
    python3 mm_collect.py --out ./memlog --quick

    # 指定板子
    python3 mm_collect.py --host 172.19.2.244 --port 8766 --out ./memlog

产出:
    memlog/
      dump_t0.txt          完整的证据快照（所有命令输出首尾相接）
      meta.txt             固件版本、采样时间、采集项清单
      check.txt            mm_checklog.py 的自检结果
      summary.csv          每轮的 phymm/heap 数值（多轮时）

后续:
    python3 mm_parse.py memlog/dump_t0.txt --elf-aos .../aos.elf --elf-user .../user.elf

依赖: mcp 库（用 ~/.anyka-dev-mcp-venv/bin/python 运行）
"""

import argparse
import asyncio
import json
import os
import sys
import time

__version__ = "1.4.2"

# (命令, 等待秒数, 分组说明)
FULL_SET = [
    ("uname", 2, "固件版本"),
    ("uptime", 2, "运行时长"),
    ("phymm", 3, "物理内存总账"),
    ("free -d", 3, "phymm + heap 双行"),
    ("kdumpsys mm", 4, "内核堆概览 + 任务统计"),
    ("dumpsys mm", 3, "用户堆概览"),
    ("kdumpsys shm_info", 4, "共享内存"),
    ("dumpsys large_mm 0", 5, "≥1MB 大块"),
    ("dumpsys trace 512", 6, "用户块明细 + 回溯"),
    ("kdumpsys trace 512", 10, "内核块明细 + 回溯"),
]

QUICK_SET = [
    ("uname", 2, "固件版本"),
    ("phymm", 3, "物理内存总账"),
    ("free -d", 3, "phymm + heap 双行"),
    ("kdumpsys mm", 4, "内核堆概览"),
    ("dumpsys mm", 3, "用户堆概览"),
    # large_mm 必须进快采：它一条命令就能把 ≥1MB 泄漏直接定位到函数+行号，
    # 而这类泄漏完全不出现在 [HEAP] UsedSz 里（实测 2026-11-23，见 pitfalls #15）。
    # 放进快采 = 第一眼就有"最省事的答案"，不必先跑一小时趋势采样。
    ("dumpsys large_mm 0", 5, "≥1MB 大块（含调用栈，可直接定位）"),
]


class Board:
    def __init__(self, host, port):
        self.host, self.port = host, port
        self._cm = None
        self.s = None

    async def __aenter__(self):
        from mcp import ClientSession
        from mcp.client.sse import sse_client
        self._cm = sse_client("http://%s:%d/sse" % (self.host, self.port))
        r, w = await self._cm.__aenter__()
        self._cs = ClientSession(r, w)
        self.s = await self._cs.__aenter__()
        await self.s.initialize()
        return self

    async def __aexit__(self, *a):
        await self._cs.__aexit__(*a)
        await self._cm.__aexit__(*a)

    async def _text(self, tool, a):
        r = await self.s.call_tool(tool, a)
        return "".join(getattr(c, "text", "") for c in r.content)

    async def cursor(self):
        return json.loads(await self._text("log_read", {"max_lines": 1})) \
            .get("next_cursor", 0)

    async def run(self, cmd, wait):
        """发一条命令，用游标隔离拿到它的完整输出"""
        cur = await self.cursor()
        await self.s.call_tool("dbg_send", {"command": cmd, "timeout": 8})
        await asyncio.sleep(wait)
        d = json.loads(await self._text(
            "log_read", {"since_cursor": cur, "max_lines": 4000}))
        lines = [l["text"] for l in d.get("lines", [])]
        # 去掉退格、去掉首行回显污染
        cleaned = []
        for ln in lines:
            ln = ln.replace("\b", "")
            cleaned.append(ln.rstrip())
        # 去掉尾部/首部的空行
        while cleaned and not cleaned[0].strip():
            cleaned.pop(0)
        while cleaned and not cleaned[-1].strip():
            cleaned.pop()
        return cleaned


def pick_summary(dump_text):
    """从一段 dump 里抽出用于趋势对比的关键数值"""
    import re
    v = {}
    m = re.search(r"\[PHYMM\].*?\n\s*(\d+)\s*\|\s*(\d+)\s*\|\s*(\d+)",
                  dump_text, re.S)
    if m:
        v["phymm_used"] = int(m.group(2))
        v["phymm_free"] = int(m.group(3))
    m = re.search(r"(?m)^\s*heap\s+(\d+)\s+(\d+)\s+(\d+)", dump_text)
    if m:
        v["heap_used"] = int(m.group(2))
    for side, pat in (("kernel", r"\[kernel\]\s+heap\s+size\s+overview"),
                      ("user", r"\[AOS app\]\s+heap\s+overview")):
        seg = re.split(pat, dump_text, maxsplit=1)
        if len(seg) < 2:
            continue
        m = re.search(r"\[HEAP\]\|.*?\n\s*\|\s*(\d+)\s*\|\s*(\d+)\s*\|\s*(\d+)",
                      seg[1], re.S)
        if m:
            v[side + "_total"] = int(m.group(1))
            v[side + "_used"] = int(m.group(3))
    return v


async def main(args):
    jobs = QUICK_SET if args.quick else FULL_SET
    os.makedirs(args.out, exist_ok=True)
    csv_rows = []
    meta = []

    async with Board(args.host, args.port) as b:
        st = json.loads(await b._text("serial_status", {}))
        if not st.get("connected"):
            print("串口未连接: %s" % st, file=sys.stderr)
            return 2
        meta.append("串口: %s @ %s" % (st.get("port"), st.get("baudrate")))
        print("已连接 %s @ %s" % (st.get("port"), st.get("baudrate")))

        for rnd in range(args.rounds):
            if rnd > 0:
                print("\n等待 %ds 后开始下一轮..." % args.interval)
                await asyncio.sleep(args.interval)
            print("\n===== 第 %d/%d 轮 =====" % (rnd + 1, args.rounds))
            parts = []
            parts.append("# ===== 采集时间 %s =====" %
                         time.strftime("%Y-%m-%d %H:%M:%S"))
            for cmd, wait, desc in jobs:
                print("  $ %-22s (%s)" % (cmd, desc))
                out = await b.run(cmd, wait)
                parts.append("\n# ---- $ %s    [%s] ----" % (cmd, desc))
                parts.extend(out)
            text = "\n".join(parts)
            path = os.path.join(args.out, "dump_t%d.txt" % rnd)
            with open(path, "w", encoding="utf-8") as f:
                f.write(text + "\n")
            n = text.count("\n")
            print("  -> 写入 %s  (%d 行)" % (path, n))
            row = pick_summary(text)
            row["round"] = rnd
            csv_rows.append(row)

    # meta
    with open(os.path.join(args.out, "meta.txt"), "w", encoding="utf-8") as f:
        f.write("采集时间: %s\n" % time.strftime("%Y-%m-%d %H:%M:%S"))
        f.write("采集项: %s\n" % ("quick" if args.quick else "full"))
        f.write("轮数: %d  间隔: %ds\n" % (args.rounds, args.interval))
        f.write("命令清单:\n")
        for cmd, wait, desc in jobs:
            f.write("  %-22s %s\n" % (cmd, desc))
        f.write("\n".join(meta) + "\n")

    # summary csv
    if len(csv_rows) >= 1:
        cols = ["round", "phymm_used", "phymm_free", "heap_used",
                "kernel_total", "kernel_used", "user_total", "user_used"]
        with open(os.path.join(args.out, "summary.csv"), "w",
                  encoding="utf-8") as f:
            f.write(",".join(cols) + "\n")
            for r in csv_rows:
                f.write(",".join(str(r.get(c, "")) for c in cols) + "\n")
        print("\n===== 趋势（summary.csv）=====")
        print("  " + "  ".join("%14s" % c for c in cols))
        for r in csv_rows:
            print("  " + "  ".join("%14s" % r.get(c, "-") for c in cols))

    # 自检
    print("\n===== 自检 =====")
    rc = os.system("%s %s %s" % (
        sys.executable,
        os.path.join(os.path.dirname(os.path.abspath(__file__)),
                     "mm_checklog.py"),
        os.path.join(args.out, "dump_t0.txt")))
    return 0


if __name__ == "__main__":
    if "--version" in sys.argv or "-V" in sys.argv:
        print(__version__)
        sys.exit(0)
    ap = argparse.ArgumentParser(
        description="连 MCP 采集 AOS 内存证据包",
        formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    ap.add_argument("--host", default="172.19.2.244")
    ap.add_argument("--port", type=int, default=8766)
    ap.add_argument("--out", default="./memlog")
    ap.add_argument("--rounds", type=int, default=1)
    ap.add_argument("--interval", type=int, default=60)
    ap.add_argument("--quick", action="store_true", help="只采关键几项")
    args = ap.parse_args()
    try:
        sys.exit(asyncio.run(main(args)))
    except KeyboardInterrupt:
        print("\n已中断")
        sys.exit(130)
