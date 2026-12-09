#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
连续采样堆用量，判断"单调增长"还是"稳态回弹" —— 泄漏判定的第一步。

为什么不能只采两次：
    堆是 1MB 粒度扩展的（RHINO_CONFIG_MM_EXTEND_SIZE），两次采样的差值里
    混着扩展噪声，单点对比必然误判。至少 5 轮、看趋势，才能定性。

为什么不用 log_grep：
    log_grep 搜整个缓冲区，会把采集之前别人敲的命令输出也捞出来。
    本脚本用 log_read 的 since_cursor 做增量隔离。

用法:
    # 不知道泄漏多快时（最常见）：按小时级试探，60s 采一次，采 10 轮 = 10 分钟
    python3 mm_watch.py --side both

    # 已知时间量级时，用 --span 自动套参数（见 SKILL.md 〇.5 换算表）
    python3 mm_watch.py --side both --span min     # 分钟级：10s × 12 = 2 分钟
    python3 mm_watch.py --side both --span day     # 半天/整天：120s × 12 = 24 分钟
    python3 mm_watch.py --side both --span week    # 几天：300s × 12 = 1 小时

    --cmd 可以换任意命令（默认按 side 选 dumpsys mm / kdumpsys mm）:
    python3 mm_watch.py --side user --cmd "free -d"

注意: 采样间隔不要 < 30s（分钟级除外），否则 1MB 堆扩展跳变本身就是噪声。

输出:
    每轮一行 CSV：round,elapsed,heap_used,pool_used,total_or_phymm,raw
    末尾给出趋势判定：单调增长 / 稳态 / 数据不足

依赖: mcp 库（pip install mcp，或用 ~/.anyka-dev-mcp-venv/bin/python）
"""

import argparse
import asyncio
import csv
import json
import re
import sys

__version__ = "1.4.2"

DEFAULT_CMDS = {
    "kernel": "kdumpsys mm",
    "user": "dumpsys mm",
}

# [HEAP] 行:  |    1048576 |     564712 |     483864 | ...
RE_HEAP = re.compile(
    r"^\s*\|\s*(\d+)\s*\|\s*(\d+)\s*\|\s*(\d+)\s*\|\s*(\d+)\s*\|\s*(\d+)\s*\|")
# [POOL] 汇总行:  |      65536 |      36232 |      29304 | ...
RE_POOL = re.compile(
    r"^\[POOL\]\| PoolSz.*?\|\s*$")
# free -d:  heap      1048576      112192      936384
RE_FREE_D = re.compile(r"^heap\s+(\d+)\s+(\d+)\s+(\d+)")
# phymm:  [PHYMM] 行下方的数字行
RE_PHYMM = re.compile(r"^\s+(\d+)\s*\|\s*(\d+)\s*\|\s*(\d+)\s*\|\s*(\d+)\s*\|$")


def parse_snapshot(lines, side):
    """从一段输出里抽出 (heap_used, pool_used, extra)"""
    heap_used = None
    pool_used = None
    extra = None
    in_heap_table = False
    in_pool_table = False
    for ln in lines:
        ln = ln.replace("\b", "").rstrip()
        if "[HEAP]|" in ln:
            in_heap_table = True
            in_pool_table = False
            continue
        if "[POOL]|" in ln and "PoolSz" in ln:
            in_pool_table = True
            in_heap_table = False
            continue
        if "[POOL]|" in ln and "BlkSize" in ln:
            in_pool_table = False
            continue
        m = RE_HEAP.match(ln)
        if m and in_heap_table:
            # Total, Free, Used, MaxUsed, MaxFreeBlk
            extra = int(m.group(1))
            heap_used = int(m.group(3))
            in_heap_table = False
            continue
        m = RE_HEAP.match(ln)
        if m and in_pool_table:
            pool_used = int(m.group(3))
            in_pool_table = False
            continue
        m = RE_FREE_D.match(ln)
        if m:
            extra = int(m.group(1))
            heap_used = int(m.group(2))
            continue
        m = RE_PHYMM.match(ln)
        if m and extra is None:
            extra = int(m.group(1))
    return heap_used, pool_used, extra


class Mcp:
    def __init__(self, host, port):
        self.host, self.port = host, port

    async def __aenter__(self):
        from mcp import ClientSession
        from mcp.client.sse import sse_client
        self._sc = sse_client("http://%s:%d/sse" % (self.host, self.port))
        r, w = await self._sc.__aenter__()
        self._sess = ClientSession(r, w)
        self.s = await self._sess.__aenter__()
        await self.s.initialize()
        return self

    async def __aexit__(self, *a):
        await self._sess.__aexit__(*a)
        await self._sc.__aexit__(*a)

    async def _text(self, tool, args):
        r = await self.s.call_tool(tool, args)
        return "".join(getattr(c, "text", "") for c in r.content)

    async def cursor(self):
        d = json.loads(await self._text("log_read", {"max_lines": 1}))
        return d.get("next_cursor", 0)

    async def send(self, cmd):
        await self.s.call_tool("dbg_send", {"command": cmd, "timeout": 8})

    async def since(self, cur, limit=2000):
        d = json.loads(await self._text(
            "log_read", {"since_cursor": cur, "max_lines": limit}))
        return [l["text"] for l in d.get("lines", [])], d.get("next_cursor", cur)


def parse_phymm(lines):
    """从 phymm 输出里取 (total, used)。取不到返回 (None, None)"""
    for ln in lines:
        ln = ln.replace("\b", "").rstrip()
        m = RE_PHYMM.match(ln)
        if m:
            return int(m.group(1)), int(m.group(2))
    return None, None


async def run_side(mcp, side, cmd, rounds, interval, writer):
    """每轮同时采目标命令 + phymm。

    为什么必须同时采 phymm（实测踩过，2026-11-23 av130）：
        ≥1MB 的分配走 large_malloc，直接 VMM 整页映射，**不进入 TLF 堆**，
        所以 dumpsys/kdumpsys mm 的 UsedSz 完全不反映它。
        实测持续泄漏 1MB 大块的场景：heap_used 只涨 8576 字节（小块），
        而 phymm_used 每轮涨 1056768 —— 只看堆会判成"非泄漏"，误报！
        堆收缩（k_mm_shrink）还会让 heap_used 回落，进一步掩盖趋势。
    """
    print("=== 采样 %s: %s + phymm × %d 轮，间隔 %ds"
          % (side, cmd, rounds, interval))
    heap_samples, phymm_samples = [], []
    cur = await mcp.cursor()
    for i in range(rounds):
        await mcp.send(cmd)
        await asyncio.sleep(min(interval, 3) + 1)
        lines, cur = await mcp.since(cur)
        hu, pu, ex = parse_snapshot(lines, side)

        await mcp.send("phymm")
        await asyncio.sleep(3)
        plines, cur = await mcp.since(cur)
        ptot, pused = parse_phymm(plines)

        if hu is None and pused is None:
            print("  轮 %d: 解析失败（输出可能被截断）" % (i + 1))
            continue
        heap_samples.append(hu)
        phymm_samples.append(pused)
        if writer:
            writer.writerow([side, i + 1, i * interval, hu, pu, ex, pused])
        print("  轮 %-2d heap_used=%-9s pool_used=%-6s phymm_used=%s"
              % (i + 1, hu, pu, pused))
        if i < rounds - 1:
            await asyncio.sleep(interval)
    return heap_samples, phymm_samples


def verdict(samples):
    """判泄漏必须看"后半段是否还在涨"。

    坑（实测踩过）：第 1 轮采样常常偏高或偏低 —— 上一条命令的残留输出、
    堆刚扩展完还没收缩等。只看首→末会把一次预热波动判成"单调增长"。
    所以丢弃第 1 轮，用第 2 轮起判断；并要求"后半段仍在增长"才叫泄漏。
    """
    if len(samples) < 4:
        return "数据不足（建议至少 5 轮，当前 %d）" % len(samples)
    s = samples[1:]                      # 丢弃预热轮
    ups = sum(1 for i in range(1, len(s)) if s[i] > s[i - 1])
    down = sum(1 for i in range(1, len(s)) if s[i] < s[i - 1])
    same = sum(1 for i in range(1, len(s)) if s[i] == s[i - 1])
    delta = s[-1] - s[0]
    span = "第2轮 %d → 末轮 %d，差 %+d，涨%d/平%d/跌%d" \
           % (s[0], s[-1], delta, ups, same, down)

    if down == 0 and ups == 0:
        return "完全稳态（%s）→ 无泄漏" % span
    if delta <= 0:
        return "稳态/回落（%s）→ 非泄漏" % span
    if down == 0 and ups >= len(s) - 1:
        return "持续单调上涨（%s）→ 高度疑似泄漏，转 mm_parse.py 定位" % span
    if ups > down:
        return "总体上涨但有回弹（%s）→ 疑似缓存/峰值增长，需确认基数是否可回收" % span
    return "波动无明显趋势（%s）→ 延长采样或换 --cmd 观察单项" % span


async def main(args):
    writer = None
    fh = None
    if args.out:
        fh = open(args.out, "w", newline="", encoding="utf-8")
        writer = csv.writer(fh)
        writer.writerow(["side", "round", "elapsed_s", "heap_used",
                         "pool_used", "total_or_phymm", "phymm_used"])
    results = {}
    sides = ["kernel", "user"] if args.side == "both" else [args.side]
    async with Mcp(args.host, args.port) as m:
        for side in sides:
            cmd = args.cmd or DEFAULT_CMDS[side]
            results[side] = await run_side(
                m, side, cmd, args.rounds, args.interval, writer)
    if fh:
        fh.close()
        print("\nCSV 已写入: %s" % args.out)
    print()
    for side, (hs, ps) in results.items():
        hs = [x for x in hs if x is not None]
        ps = [x for x in ps if x is not None]
        print("[%s] 堆 UsedSz : %s" % (side, verdict(hs)))
        if ps:
            pv = verdict(ps)
            print("[%s] phymm    : %s" % (side, pv))
            # phymm 涨而堆不涨 = 大块/共享内存/DMA 泄漏（堆统计看不见）
            if "上涨" in str(pv) and ("稳态" in verdict(hs) or "回落" in verdict(hs)):
                print("        ^^ 堆没涨但 phymm 在涨：这是 >=1MB 大块、共享内存或 DMA 的")
                print("           泄漏。堆统计(ALL BLOCKS)看不到它们，需看")
                print("           `dumpsys large_mm 0` 与 `kdumpsys shm_info`。")
    return 0


if __name__ == "__main__":
    if "--version" in sys.argv or "-V" in sys.argv:
        print(__version__)
        sys.exit(0)
    ap = argparse.ArgumentParser(
        description="连续采样 AOS 堆用量，判断是否单调增长",
        formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    ap.add_argument("--side", choices=["kernel", "user", "both"], default="user")
    ap.add_argument("--cmd", default=None,
                    help="自定义命令（默认 kernel=kdumpsys mm, user=dumpsys mm）")
    # 默认值 = SKILL.md 〇.5 的"未量化时默认策略"：小时级起步，60s × 10 轮
    ap.add_argument("--rounds", type=int, default=10)
    ap.add_argument("--interval", type=int, default=60,
                    help="轮间隔秒数（默认 60s，对应未量化时的小时级试探）。"
                         "注意：非分钟级泄漏不要 < 30s，否则 1MB 堆扩展跳变本身就是噪声")
    ap.add_argument("--span", choices=["min", "hour", "day", "week"], default=None,
                    help="按用户说的'跑多久开始涨'自动选采样参数（优先于 --rounds/--interval）："
                         "min=分钟级(10s×12) hour=小时级(60s×10) day=半天/整天(120s×12) "
                         "week=几天(300s×12)")
    ap.add_argument("--host", default="172.19.2.244")
    ap.add_argument("--port", type=int, default=8766)
    ap.add_argument("--out", default=None, help="CSV 输出路径")
    args = ap.parse_args()

    # 时间量级 -> 采样参数（SKILL.md 〇.5 的换算表）
    SPAN_PRESET = {
        "min":  (12, 10),    # 分钟级泄漏：10s × 12 = 2 分钟
        "hour": (10, 60),    # 小时级：60s × 10 = 10 分钟
        "day":  (12, 120),   # 半天/整天：120s × 12 = 24 分钟
        "week": (12, 300),   # 几天：300s × 12 = 1 小时
    }
    if args.span:
        r, i = SPAN_PRESET[args.span]
        args.rounds, args.interval = r, i
        print("[--span %s] 采样参数自动设为 %d 轮 × %ds = 约 %d 分钟"
              % (args.span, r, i, r * i // 60))
    elif args.interval < 30 and args.interval >= 0:
        print("[提醒] --interval %ds < 30s：非分钟级泄漏下，1MB 堆扩展跳变"
              "会被误判为泄漏。分钟级泄漏可忽略此提醒。" % args.interval)

    try:
        sys.exit(asyncio.run(main(args)))
    except KeyboardInterrupt:
        print("\n已中断")
        sys.exit(130)
