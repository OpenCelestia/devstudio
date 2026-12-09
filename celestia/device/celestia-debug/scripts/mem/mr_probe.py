#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
能力探测 —— 判定本 skill 该走哪种工作场景，并给出下一步。

三个场景（对应 SKILL.md 的 A/B/C）：
    A  能连板  → 由我主导上板分阶段采集（需先问清业务命令）
    B  只有日志 → 分析日志出报告（需确认日志是否覆盖"业务前+业务后"）
    C  都不行  → 向用户索取（说清楚要什么、怎么取），并问能否让我上板采

用法:
    python3 mr_probe.py                         # 用默认地址探测
    python3 mr_probe.py --host 1.2.3.4 --port 8766
    python3 mr_probe.py --log ./memlog          # 同时评估已有日志目录

输出:
    SCENE=A / B / C  + 理由 + 下一步命令
    --log 给出目录时，附带对该目录的日志充分性速评（调用 mr_checklog）

退出码: 0=A  1=B  2=C  3=A 可达但串口未连（按 C 处理）
"""

import argparse
import glob
import json
import os
import subprocess
import sys

__version__ = "1.0.2"

SKILL_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def probe_mcp(host, port, timeout=6):
    try:
        import asyncio
        from mcp import ClientSession
        from mcp.client.sse import sse_client
    except ImportError:
        return None, "缺 mcp 库（请用 ~/.anyka-dev-mcp-venv/bin/python 运行）"

    async def run():
        async with sse_client("http://%s:%d/sse" % (host, port)) as (r, w):
            async with ClientSession(r, w) as s:
                await s.initialize()
                res = await s.call_tool("serial_status", {})
                return json.loads("".join(getattr(c, "text", "") for c in res.content))

    try:
        return asyncio.run(asyncio.wait_for(run(), timeout=timeout)), None
    except Exception as e:
        return None, "%s: %s" % (type(e).__name__, e)


def has_logs(path):
    if not path:
        return []
    if os.path.isdir(path):
        return sorted(glob.glob(os.path.join(path, "*.txt")) +
                      glob.glob(os.path.join(path, "*.log")))
    if os.path.exists(path):
        return [path]
    return []


def quick_log_verdict(files):
    """直接调用 mr_checklog 拿结论层级，避免重复实现"""
    if not files:
        return None, ""
    try:
        out = subprocess.run([sys.executable, os.path.join(SKILL_DIR, "scripts", "mr_checklog.py")]
                             + files, capture_output=True, text=True, timeout=60).stdout
        for line in out.splitlines():
            if "结论层级" in line or "结论" in line:
                return out, line.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return None, ""


def main():
    ap = argparse.ArgumentParser(
        description="判定 AOS 占用报告该走哪个场景",
        formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    ap.add_argument("--host", default="172.19.2.244")
    ap.add_argument("--port", type=int, default=8766)
    ap.add_argument("--log", default=None, help="已有日志文件或目录")
    ap.add_argument("--timeout", type=float, default=6.0)
    ap.add_argument("-V", "--version", action="version", version=__version__)
    args = ap.parse_args()

    files = has_logs(args.log)
    print("探测 MCP http://%s:%d ..." % (args.host, args.port))
    st, err = probe_mcp(args.host, args.port, args.timeout)

    # ---- 场景 A：能连板 ----
    if st is not None and st.get("connected"):
        print("  MCP 可达，串口已连接: %s @ %s" % (st.get("port"), st.get("baudrate")))
        print("\nSCENE=A  可由我主导上板分阶段采集")
        print("  下一步：先问清业务（不能猜）：")
        print("    1) 把业务跑起来的完整命令是什么？（能直接粘到 shell 执行的原文）")
        print("    2) 停业务的命令？（没有也行，就少'停业务后'阶段）")
        print("    3) 业务起来后多久算稳定？（决定 settle_sec）")
        print("    4) 业务起来前，现在板子上是否已经跑着？需要我先停掉吗？")
        print("  拿到答复后：")
        print("    python3 scripts/mr_collect.py --write-template plan.json   # 按答复填")
        print("    python3 scripts/mr_collect.py --plan plan.json --out ./memlog")
        if files:
            print("\n  另：你还给了日志（%d 个文件），可作为补充或交叉验证。" % len(files))
            _, v = quick_log_verdict(files)
            if v:
                print("    日志快评: %s" % v)
        return 0

    # ---- MCP 可达但串口没连 ----
    if st is not None:
        print("  串口未连接（板子没上电/线没插）: %s"
              % {k: st.get(k) for k in ("port", "baudrate")})
        if files:
            return report_b(files)
        return report_c("MCP 可达但串口未连接")

    # ---- MCP 不可达 ----
    print("  MCP 不可达: %s" % err)
    if files:
        return report_b(files)
    return report_c("MCP 不可达且没有现成日志")


def report_b(files):
    print("\nSCENE=B  分析用户提供的日志")
    out, v = quick_log_verdict(files)
    grade_ok = False
    if out:
        # 只打印 CONCLUSION 与失败项，不重复整篇自检
        for line in out.splitlines():
            if "结论层级" in line:
                print("  " + line.strip())
                grade_ok = ("3/4" in line or "4/4" in line)
            elif line.strip().startswith("[FAIL]"):
                print("  " + line.strip())
    print("\n  下一步：")
    if grade_ok:
        # 多文件时给出可执行的整条命令；单文件给通用形式
        d = os.path.dirname(os.path.abspath(files[0]))
        if len(files) > 1:
            target = "--log %s" % d
        else:
            target = files[0]
        print("    直接出报告：")
        print("      python3 scripts/mr_parse.py %s \\" % target)
        print("        --elf-dir <工程>/workbench/workspace/image --out report.md")
        print("    （elf 目录换成实际工程路径；无 elf 也能出，只是块级只给地址）")
    else:
        print("    自检层级不足以出完整报告，先按 references/log-package.md 向用户补齐缺项；")
        print("    补齐后仍可用 mr_parse.py 出报告。")
    return 1


def report_c(reason):
    print("\nSCENE=C  需要向用户索取（%s）" % reason)
    print("  按 references/log-package.md 向用户说明：")
    print("    需要 ① 业务起来【前】的内存快照 ② 业务稳定后的快照（最好多份）")
    print("         ③ 业务启动过程中的快照（可选，但有更好）④ 固件 uname + 对应 elf")
    print("  并追加一句：")
    print("    「如果你不方便自己采，我可以直接连板子主导测试——")
    print("      请告诉我：把业务跑起来/停掉的命令、业务起来后多久算稳定。」")
    return 2


if __name__ == "__main__":
    sys.exit(main())
