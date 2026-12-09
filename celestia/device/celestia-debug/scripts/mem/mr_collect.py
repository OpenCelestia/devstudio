#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
分阶段上板采集 —— 围绕「业务生命周期」采多份快照，给 mr_parse.py 出占用报告。

为什么不能像泄漏排查那样"随时采一份"：
    占用报告的核心是"业务起来前 vs 起来后"的差。所以必须知道业务怎么起、怎么停、
    稳定要多久。这些因工程/业务而异，脚本不猜，由用户在 plan.json 里写明。

用法:
    # 1) 生成计划模板（照着改）
    python3 mr_collect.py --write-template plan.json

    # 2) 按计划采集
    python3 mr_collect.py --plan plan.json --out ./memlog

plan.json 结构（字段含义见 --write-template 生成的注释）:
{
  "board": {"host": "172.19.2.244", "port": 8766},
  "start_cmd":  "ak_rtsp_demo -Z /etc/config/rtsp.ini &",   // 起业务
  "stop_cmd":   "killall ak_rtsp_demo",                      // 停业务（可空）
  "settle_sec": 120,                                         // 起来后稳定多久再采
  "stable_rounds": 3,                                        // 稳定后采几轮
  "stable_interval": 120,                                    // 轮间隔
  "capture_during_start": true,                              // 起业务过程中也采一次
  "baseline_confirm": "business_stopped",                    // 起业务前先确认业务没跑
  "commands": ["uname","uptime","phymm","free -d","kdumpsys mm",
               "dumpsys mm","dumpsys large_mm 0","dumpsys trace 512",
               "kdumpsys trace 512"]
}

产出:
    <out>/dump_base.txt      业务起来前（基线）
    <out>/dump_start.txt     业务启动过程中（若 capture_during_start）
    <out>/dump_run1..N.txt   业务稳定后的多轮
    <out>/dump_stop.txt      停业务后（若 stop_cmd 非空）
    <out>/plan.used.json     实际执行的计划（存档）
    <out>/collect.log        采集过程日志

安全纪律:
    - 起业务前**不自动杀进程**，除非 plan 里给了 baseline_confirm=kill_and_settle。
      拿不准就让用户先手动停业务。
    - 任何一条命令执行失败都记录但不中断（业务可能不支持某条命令）。
"""

import argparse
import asyncio
import json
import os
import sys
import time

__version__ = "1.0.2"

DEFAULT_COMMANDS = [
    "uname",
    "uptime",
    "phymm",
    "free -d",
    "kdumpsys mm",
    "dumpsys mm",
    "dumpsys large_mm 0",
    "dumpsys trace 512",
    "kdumpsys trace 512",
]

# 每条命令的等待秒数（块明细大，等久一点）
WAIT = {
    "uname": 2, "uptime": 2, "phymm": 3, "free -d": 3,
    "kdumpsys mm": 5, "dumpsys mm": 4, "dumpsys large_mm 0": 5,
    "dumpsys trace 512": 8, "kdumpsys trace 512": 12,
    "kdumpsys shm_info": 5,
}

TEMPLATE = {
    "board": {"host": "172.19.2.244", "port": 8766},
    "start_cmd": "ak_rtsp_demo -Z /etc/config/rtsp.ini &",
    "stop_cmd": "",
    "settle_sec": 120,
    "stable_rounds": 3,
    "stable_interval": 120,
    "capture_during_start": True,
    "baseline_confirm": "business_stopped",
    "commands": DEFAULT_COMMANDS,
}


class Board:
    def __init__(self, host, port):
        self.host, self.port = host, port
        self._cm = self._cs = self.s = None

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
        try:
            await self._cs.__aexit__(*a)
            await self._cm.__aexit__(*a)
        except Exception:
            pass

    async def text(self, tool, args):
        r = await self.s.call_tool(tool, args)
        return "".join(getattr(c, "text", "") for c in r.content)

    async def status(self):
        return json.loads(await self.text("serial_status", {}))

    async def cursor(self):
        return json.loads(await self.text("log_read", {"max_lines": 1})).get("next_cursor", 0)

    async def run(self, cmd, wait):
        """发一条命令，用游标隔离取回它的完整输出（含回显）"""
        cur = await self.cursor()
        try:
            await self.s.call_tool("dbg_send", {"command": cmd, "timeout": 10})
        except Exception as e:
            return ["[send failed] %s" % e]
        await asyncio.sleep(wait)
        try:
            d = json.loads(await self.text("log_read", {"since_cursor": cur, "max_lines": 4000}))
        except Exception as e:
            return ["[read failed] %s" % e]
        out = []
        for l in d.get("lines", []):
            out.append(l.get("text", "").replace("\b", "").rstrip())
        while out and not out[0].strip():
            out.pop(0)
        while out and not out[-1].strip():
            out.pop()
        return out


async def snapshot(b, commands, tag, outdir, logf):
    """采一份完整快照，写 dump_<tag>.txt"""
    parts = ["# ===== 快照 %s  采集时间 %s =====" % (tag, time.strftime("%Y-%m-%d %H:%M:%S"))]
    for cmd in commands:
        wait = WAIT.get(cmd, 4)
        logf("    $ %s" % cmd)
        out = await b.run(cmd, wait)
        parts.append("\n# ---- $ %s ----" % cmd)
        parts.extend(out)
    text = "\n".join(parts)
    path = os.path.join(outdir, "dump_%s.txt" % tag)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text + "\n")
    logf("    -> %s (%d 行)" % (path, text.count("\n")))
    return path


async def main(args):
    plan = load_plan(args.plan)
    os.makedirs(args.out, exist_ok=True)
    logpath = os.path.join(args.out, "collect.log")

    def logf(msg):
        line = "[%s] %s" % (time.strftime("%H:%M:%S"), msg)
        print(line)
        with open(logpath, "a", encoding="utf-8") as f:
            f.write(line + "\n")

    with open(os.path.join(args.out, "plan.used.json"), "w", encoding="utf-8") as f:
        json.dump(plan, f, ensure_ascii=False, indent=2)

    host = plan["board"]["host"]
    port = plan["board"]["port"]
    cmds = plan["commands"]

    logf("连接 MCP %s:%d ..." % (host, port))
    async with Board(host, port) as b:
        st = await b.status()
        if not st.get("connected"):
            logf("串口未连接: %s" % st)
            return 2
        logf("已连接 %s @ %s" % (st.get("port"), st.get("baudrate")))

        # ---------- 阶段 1：基线（业务未起） ----------
        if plan.get("baseline_confirm") == "kill_and_settle":
            stop = plan.get("stop_cmd")
            if stop:
                logf("基线前置：执行 stop_cmd 并等待稳定")
                await b.run(stop, 5)
                await asyncio.sleep(max(30, plan.get("settle_sec", 60)))
        else:
            logf("基线前置：假设业务已停（baseline_confirm=business_stopped）")
            logf("  若业务其实在跑，基线会被污染——请确认。")

        logf("===== 阶段 1/4：基线（业务未起）=====")
        await snapshot(b, cmds, "base", args.out, logf)

        # ---------- 阶段 2：启动过程中 ----------
        start = plan.get("start_cmd")
        if not start:
            logf("!! 计划未给 start_cmd，无法采集运行态。终止。")
            return 1

        logf("===== 阶段 2/4：启动业务 =====")
        logf("  $ %s" % start)
        # 起业务：用 dbg_send 发出去，不等待完整输出
        try:
            await b.s.call_tool("dbg_send", {"command": start, "timeout": 8})
        except Exception as e:
            logf("  启动命令发送异常: %s" % e)
        if plan.get("capture_during_start"):
            await asyncio.sleep(3)
            logf("  采启动过程中快照")
            await snapshot(b, cmds, "start", args.out, logf)

        settle = int(plan.get("settle_sec", 120))
        logf("  等待业务稳定 %d 秒..." % settle)
        await asyncio.sleep(settle)

        # ---------- 阶段 3：稳定后多轮 ----------
        rounds = max(1, int(plan.get("stable_rounds", 3)))
        interval = int(plan.get("stable_interval", 120))
        for r in range(rounds):
            if r > 0:
                logf("  间隔 %d 秒后采下一轮..." % interval)
                await asyncio.sleep(interval)
            logf("===== 阶段 3/4：稳定态 第 %d/%d 轮 =====" % (r + 1, rounds))
            await snapshot(b, cmds, "run%d" % (r + 1), args.out, logf)

        # ---------- 阶段 4：停业务后 ----------
        stop = plan.get("stop_cmd")
        if stop:
            logf("===== 阶段 4/4：停业务 =====")
            logf("  $ %s" % stop)
            await b.run(stop, 5)
            await asyncio.sleep(max(30, settle // 2))
            await snapshot(b, cmds, "stop", args.out, logf)
        else:
            logf("计划未给 stop_cmd，跳过停业务阶段。")

    logf("采集完成。下一步：")
    logf("  python3 mr_parse.py --log %s --elf-dir <工程>/workbench/workspace/image "
         "--out %s/report.md" % (args.out, args.out))
    return 0


def load_plan(path):
    with open(path, "r", encoding="utf-8") as f:
        plan = json.load(f)
    for k, v in TEMPLATE.items():
        plan.setdefault(k, v)
    return plan


def write_template(path):
    doc = dict(TEMPLATE)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=2)
    print("计划模板已写入: %s" % path)
    print("""
请按你的业务修改以下字段后重新运行 --plan：

  start_cmd          把业务跑起来的完整命令（必须能直接粘到 shell 执行）
  stop_cmd           停业务命令（留空则跳过"停业务后"阶段）
  settle_sec         业务起来后等待多久才算稳定（秒）——按业务实际收敛时间填
  stable_rounds      稳定后采几轮（≥2 才能判趋势，≥3 更稳）
  stable_interval    轮间隔（秒）
  capture_during_start  true 则在启动过程中也采一份（强烈建议开）
  baseline_confirm    "business_stopped" 表示你已手动停好业务；
                      "kill_and_settle" 则脚本会用 stop_cmd 先停再等稳定

命令清单 commands 一般不用改，除非板子不支持某条（脚本会记录失败但不中断）。
""")


def cli():
    ap = argparse.ArgumentParser(
        description="分阶段上板采集 AOS 内存快照",
        formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    ap.add_argument("--plan", default=None, help="plan.json 路径")
    ap.add_argument("--out", default="./memlog", help="输出目录")
    ap.add_argument("--write-template", nargs="?", const="plan.json",
                    default=None, metavar="PATH", help="生成计划模板并退出")
    ap.add_argument("-V", "--version", action="version", version=__version__)
    args = ap.parse_args()

    if args.write_template:
        write_template(args.write_template)
        return 0
    if not args.plan:
        ap.print_help()
        print("\n提示：先 --write-template plan.json 生成计划模板。")
        return 1
    try:
        return asyncio.run(main(args))
    except KeyboardInterrupt:
        print("\n已中断")
        return 130


if __name__ == "__main__":
    sys.exit(cli())
