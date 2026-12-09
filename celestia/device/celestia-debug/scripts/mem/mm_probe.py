#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
模式探测 —— 30 秒内判定该走 A（直连上板）/ B（用户日志）/ C（索取日志）。

为什么不用 /tmp/anyka_mcp.py：
    那是临时文件，重启就没了。skill 必须自包含。

用法:
    python3 mm_probe.py                       # 用默认地址
    python3 mm_probe.py --host 172.19.2.244 --port 8766
    python3 mm_probe.py --log /path/to/board.log   # 同时看有没有现成日志

输出:
    MODE=A / MODE=B / MODE=C + 理由 + 下一步命令
退出码:
    0 = 模式 A（MCP 可用）
    1 = 模式 B（MCP 不可用但已有日志）
    2 = 模式 C（两者都没有）
    3 = 模式 A 但串口未连接（板子没上电，按 C 处理）
"""

import argparse
import os
import sys

__version__ = "1.4.2"


def probe_mcp(host, port, timeout=6):
    """返回 (status_dict or None, 错误说明)"""
    try:
        import asyncio, json
        from mcp import ClientSession
        from mcp.client.sse import sse_client
    except ImportError:
        return None, "缺 mcp 库（用 ~/.anyka-dev-mcp-venv/bin/python 运行）"

    async def run():
        async with sse_client("http://%s:%d/sse" % (host, port)) as (r, w):
            async with ClientSession(r, w) as s:
                await s.initialize()
                res = await s.call_tool("serial_status", {})
                txt = "".join(getattr(c, "text", "") for c in res.content)
                return json.loads(txt)

    try:
        # asyncio.timeout 需要 3.11+；venv 是 3.10，用 wait_for
        return asyncio.run(asyncio.wait_for(run(), timeout=timeout)), None
    except Exception as e:
        return None, "%s: %s" % (type(e).__name__, e)


def main():
    ap = argparse.ArgumentParser(
        description="判定 AOS 内存排查走哪个模式",
        formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    ap.add_argument("--host", default="172.19.2.244")
    ap.add_argument("--port", type=int, default=8766)
    ap.add_argument("--log", default=None, help="已有的日志文件路径（可选）")
    ap.add_argument("--timeout", type=float, default=6.0)
    ap.add_argument("-V", "--version", action="version", version=__version__)
    args = ap.parse_args()

    print("探测 MCP http://%s:%d ..." % (args.host, args.port))
    st, err = probe_mcp(args.host, args.port, args.timeout)

    if st is not None:
        print("  MCP 可达")
        if st.get("connected"):
            print("  串口已连接: %s @ %s" % (st.get("port"), st.get("baudrate")))
            print("\nMODE=A  直连上板，全自动采集")
            print("  下一步:")
            print("    ~/.anyka-dev-mcp-venv/bin/python scripts/mm_collect.py "
                  "--out ./memlog --quick")
            return 0
        print("  串口未连接（板子没上电？线没插？）: %s"
              % {k: st.get(k) for k in ("port", "baudrate", "connected_at")})
        # 串口没连：有日志就走 B，否则 C
        if args.log and os.path.exists(args.log):
            return report_b(args.log)
        return report_c("MCP 可达但串口未连接")
    else:
        print("  MCP 不可达: %s" % err)

    if args.log and os.path.exists(args.log):
        return report_b(args.log)
    return report_c("MCP 不可达且没有现成日志")


def report_b(path):
    print("\nMODE=B  分析用户提供的日志")
    print("  下一步（先自检，不要直接分析）:")
    print("    python3 scripts/mm_checklog.py %s" % path)
    return 1


def report_c(reason):
    print("\nMODE=C  需要向用户索取日志（%s）" % reason)
    print("  按 references/log-package.md 第八节模板向用户索取；")
    print("  最少要: uname + phymm + free -d + kdumpsys mm + dumpsys mm，")
    print("          并在同一业务状态下隔 5 分钟再采一次。")
    return 2


if __name__ == "__main__":
    sys.exit(main())
