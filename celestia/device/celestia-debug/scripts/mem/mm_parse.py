#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
dumpsys/kdumpsys mm_info 输出的解析器 —— 把 Caller 地址批量变成泄漏热点排名。

为什么需要它：
    dumpsys mm_info 一次输出几百到上千个块，每个块带一个 Caller 地址。
    手工 addr2line 一个个解析不现实，而且内核/用户混在一份日志里时，
    还要先分清哪条地址该用哪个 elf。本脚本这两件事一起做。

用法:
    python3 mm_parse.py <dump.txt> --elf-aos <aos.elf> --elf-user <user.elf>
    python3 mm_parse.py dump.txt --top 20
    cat /tmp/dump.txt | python3 mm_parse.py - --top 15

    从串口直接抓（需要 mcp 库和 MCP 服务可达）:
    python3 mm_parse.py --capture "kdumpsys mm_info" --host 172.19.2.244 --port 8766

输入:
    把 dumpsys mm_info / kdumpsys mm_info / kmmlk N / mmlk N 的输出**原样**保存成文件。
    多余的行（提示符、日志）自动忽略。

输出:
    1) 染色异常块（Chk 非 OK）单独列出 —— 这是内存损坏，不是泄漏
    2) 按 (函数, 文件:行) 聚合的 Top-N 热点表：块数 / 总字节 / 平均块大小
    3) 未解析的地址（elf 不匹配或栈误判）单独列出，不会被静默丢弃

addr2line 选择：
    - 地址高 4 位是 0x80xx/0xC0xx -> 内核，用 --elf-aos
    - 地址是 0x10xx/0x11xx/0x12xx -> 用户，用 --elf-user
    - 命中不了就记为 unknown，不猜

依赖: 只需 arm-none-eabi-addr2line 在 PATH 里（或 --addr2line 指定路径）。
"""

import argparse
import bisect
import collections
import os
import re
import subprocess
import sys

__version__ = "1.4.2"

ADDR2LINE = "arm-none-eabi-addr2line"
NM = "arm-none-eabi-nm"

# 块行: 0x10370770  used    4192   OK  0x101be8ec  (0x... <- 0x...)
RE_BLOCK = re.compile(
    r'^(?P<blk>0x[0-9a-fA-F]{8})'
    r'\s+(?P<stat>used|free)'
    r'\s+(?P<len>SENTL|\d+)'
    r'\s+(?P<chk>\S+)'
    r'\s+(?P<caller>0x[0-9a-fA-F]+)'
    r'(?:\s+\((?P<stack>[^)]*)\))?'
)


def classify_addr(addr):
    """地址 -> 'kernel' / 'user' / None"""
    try:
        v = int(addr, 16)
    except ValueError:
        return None
    # 内核: 0x80000000 ~ 0x8FFFFFFF，扩展堆 0xC0000000+，IO 0xF0000000+
    if 0x80000000 <= v < 0x90000000 or 0xC0000000 <= v < 0xD0000000:
        return "kernel"
    # 用户: app 虚拟地址空间从 0x10000000 起（APP_ID * 128MB）
    if 0x10000000 <= v < 0x80000000:
        return "user"
    return None


def parse_dump(path):
    """返回 [(blk_addr, stat, length, chk, caller, [stack...]), ...]"""
    blocks = []
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.rstrip("\n\r")
            # 去除 ANSI/退格残留（串口抓的日志里可能有）
            line = line.replace("\b", "")
            m = RE_BLOCK.match(line)
            if not m:
                continue
            stack = []
            if m.group("stack"):
                stack = [s.strip() for s in m.group("stack").split("<-") if s.strip()]
            blocks.append((
                m.group("blk"),
                m.group("stat"),
                m.group("len"),
                m.group("chk"),
                m.group("caller"),
                stack,
            ))
    return blocks


class FuncTable:
    """从 nm -S 建函数地址区间表，用来判定一个地址是否真的落在某个函数体内。

    为什么必须做这一步：
        addr2line 对 .rodata/.data 里的地址会返回"它前面最近的符号名"，
        于是 0x8016cd24（在 syscall_tbl 数据表里）会被解析成
        "__post_rodata_start" 之类，制造出并不存在的"热点"。
        实测 av130 内核 dump 里有 67 个块命中这种假地址。
    """

    def __init__(self, elf, nm_exe=NM):
        self.starts = []
        self.funcs = []      # (start, end, name)
        self.data = []       # (start, end) 数据符号区间
        self.data_starts = []
        if not elf:
            return
        try:
            out = subprocess.run([nm_exe, "-S", elf], capture_output=True,
                                 text=True, timeout=120).stdout
        except (OSError, subprocess.SubprocessError):
            return
        raw = []
        dat = []
        for line in out.splitlines():
            p = line.split()
            # 有 size 的:   addr size type name   (4 段)
            # 无 size 的:   addr type name        (3 段，汇编函数/局部标签常这样)
            if len(p) == 4 and p[2] in ("T", "t", "W", "w"):
                try:
                    raw.append((int(p[0], 16), int(p[1], 16), p[3]))
                except ValueError:
                    pass
            elif len(p) == 3 and p[1] in ("T", "t", "W", "w"):
                try:
                    raw.append((int(p[0], 16), 0, p[2]))
                except ValueError:
                    pass
            # 数据符号（R/r/D/d/B/b/A/a/G/g）：带 size 的才有意义
            if len(p) == 4 and p[2] in ("R", "r", "D", "d", "B", "b", "A", "a"):
                try:
                    addr, size = int(p[0], 16), int(p[1], 16)
                    if size > 0:
                        dat.append((addr, addr + size))
                except ValueError:
                    pass
        raw.sort()
        # size 为 0 的符号，用"下一个符号起点"兜底，避免整段失效
        for i, (addr, size, name) in enumerate(raw):
            end = addr + size if size > 0 else (
                raw[i + 1][0] if i + 1 < len(raw) else addr + 4)
            self.funcs.append((addr, end, name))
            self.starts.append(addr)
        dat.sort()
        self.data = dat
        self.data_starts = [d[0] for d in dat]

    def in_data(self, addr):
        """地址是否落在一个已知数据符号的区间内（如 syscall_tbl）"""
        if not self.data_starts:
            return False
        i = bisect.bisect_right(self.data_starts, addr) - 1
        if i < 0:
            return False
        start, end = self.data[i]
        return start <= addr < end

    def contains(self, addr):
        """地址是否落在某个真实函数体内（且不在数据符号内）"""
        if self.in_data(addr):
            return False
        if not self.starts:
            return False
        i = bisect.bisect_right(self.starts, addr) - 1
        if i < 0:
            return False
        start, end, _ = self.funcs[i]
        return start <= addr < end


class Resolver:
    """按 内核/用户 分两组批量 addr2line"""

    def __init__(self, elf_kernel, elf_user, exe=ADDR2LINE, nm_exe=NM):
        self.elf = {"kernel": elf_kernel, "user": elf_user}
        self.exe = exe
        self.cache = {}
        self.ftab = {
            "kernel": FuncTable(elf_kernel, nm_exe),
            "user": FuncTable(elf_user, nm_exe),
        }

    def batch(self, addrs):
        """把一批地址按 elf 分组，一次 addr2line 解析完"""
        groups = collections.defaultdict(list)
        for a in addrs:
            kind = classify_addr(a)
            if kind is None or not self.elf.get(kind):
                self.cache[a] = None
                continue
            if a in self.cache:
                continue
            # 关键：不在任何函数体内 -> 是数据段/垃圾地址，直接判无效，
            # 不让 addr2line 给出"邻近符号"的假名字
            try:
                if not self.ftab[kind].contains(int(a, 16)):
                    self.cache[a] = None
                    continue
            except ValueError:
                self.cache[a] = None
                continue
            groups[kind].append(a)
        for kind, addrs in groups.items():
            self._run(kind, addrs)

    def _run(self, kind, addrs):
        if not addrs:
            return
        cmd = [self.exe, "-f", "-e", self.elf[kind]] + addrs
        try:
            out = subprocess.run(cmd, capture_output=True, text=True,
                                 timeout=120).stdout.splitlines()
        except (OSError, subprocess.SubprocessError) as e:
            print("WARN: addr2line 失败(%s): %s" % (kind, e), file=sys.stderr)
            for a in addrs:
                self.cache[a] = None
            return
        # -f 输出是 函数名/位置 交替两行
        for i, a in enumerate(addrs):
            fn = out[2 * i] if 2 * i < len(out) else "?"
            loc = out[2 * i + 1] if 2 * i + 1 < len(out) else "?:?"
            if fn.strip() in ("?", "??") or loc.strip().startswith("??"):
                self.cache[a] = None
            else:
                self.cache[a] = (fn.strip(), loc.strip())

    def get(self, a):
        return self.cache.get(a)


def fmt_loc(loc):
    """把绝对路径裁短成 os/... 或 apps/..."""
    if not loc or loc == "??:0":
        return loc or "?"
    parts = loc.rsplit("/", 1)
    path = parts[0] if len(parts) == 2 else loc
    for key in ("/os/", "/apps/", "/platform/", "/workbench/"):
        if key in path:
            return key.strip("/") + "/" + path.split(key, 1)[1] + \
                   (":" + parts[1] if len(parts) == 2 else "")
    return loc


def main():
    ap = argparse.ArgumentParser(
        description="解析 dumpsys mm_info 输出，按调用点聚合泄漏热点",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__)
    ap.add_argument("dump", nargs="?",
                    help="dump 文件路径，- 表示 stdin")
    ap.add_argument("--elf-aos", default=None, help="内核 aos.elf 路径")
    ap.add_argument("--elf-user", default=None, help="用户 user.elf 路径")
    ap.add_argument("--addr2line", default=ADDR2LINE)
    ap.add_argument("--top", type=int, default=15, help="热点表显示条数")
    ap.add_argument("--depth", type=int, default=0,
                    help="用回溯栈第 N 层(1=Caller,2=回溯第2项...)代替 Caller 聚合；"
                         "0 表示用 Caller")
    ap.add_argument("--side", choices=["all", "kernel", "user"], default="all",
                    help="只看某一侧的块。内核块数量常是用户侧的 8~10 倍，"
                         "会淹没业务泄漏热点；查 app 泄漏时用 --side user")
    ap.add_argument("--capture", default=None,
                    help="直接发命令抓取（需 mcp 库 + --host/--port）")
    ap.add_argument("--host", default="172.19.2.244")
    ap.add_argument("--port", type=int, default=8766)
    ap.add_argument("-V", "--version", action="version", version=__version__)
    args = ap.parse_args()

    if args.capture:
        text = capture(args.host, args.port, args.capture)
        if text is None:
            return 1
        blocks = parse_text(text)
    else:
        src = args.dump
        if src is None or (src == "-" and sys.stdin.isatty()):
            ap.print_help()
            return 1
        if src == "-":
            blocks = parse_text(sys.stdin.read())
        else:
            if not os.path.exists(src):
                print("找不到文件: %s" % src, file=sys.stderr)
                return 1
            blocks = parse_dump(src)

    if not blocks:
        print("没有解析到任何内存块。确认输入是 dumpsys mm_info / kmmlk N 的输出。",
              file=sys.stderr)
        return 1

    # 1) 染色异常
    bad = [b for b in blocks if b[3] != "OK"]
    print("=" * 74)
    print("内存块总数: %d    染色异常: %d" % (len(blocks), len(bad)))
    print("=" * 74)
    if bad:
        print("\n!! 染色异常块（内存损坏，不是泄漏，先查越界写）：")
        for b in bad[:50]:
            print("   %s  %s  len=%s  chk=%s  caller=%s"
                  % (b[0], b[1], b[2], b[3], b[4]))
        print()

    # 2) 取聚合锚点
    used = [b for b in blocks if b[1] == "used" and b[2] != "SENTL"]
    if args.side != "all":
        keep = args.side
        before = len(used)
        used = [b for b in used if classify_addr(b[0]) == keep]
        print("\n[--side %s] 已过滤：%d 个块中保留 %d 个"
              % (keep, before, len(used)))
        if not used:
            print("该侧没有已分配的块。确认 dump 里是否包含这一侧的数据。")
            return 0

    def anchor(b):
        if args.depth <= 0:
            return b[4]
        # depth=1 -> stack[0]，depth=2 -> stack[1]
        i = args.depth - 1
        return b[5][i] if i < len(b[5]) else b[4]

    addrs = set(anchor(b) for b in used)
    for b in used:
        addrs.add(b[4])
        addrs.update(b[5])

    resolver = Resolver(args.elf_aos, args.elf_user, args.addr2line)
    resolver.batch([a for a in addrs if a])

    # 3) 聚合
    agg = collections.defaultdict(lambda: {"cnt": 0, "bytes": 0, "sizes": []})
    unresolved = collections.Counter()
    for b in used:
        a = anchor(b)
        loc = resolver.get(a)
        if a in ("0x0", "0x00000000") or loc is None:
            unresolved[a] += 1
            key = ("<未解析>", a)
        else:
            key = (loc[0], fmt_loc(loc[1]))
        n = int(b[2]) if b[2].isdigit() else 0
        agg[key]["cnt"] += 1
        agg[key]["bytes"] += n
        agg[key]["sizes"].append(n)

    total_used = sum(v["bytes"] for v in agg.values())

    print("\nTop %d 分配热点（按总字节降序）  合计已用: %d 字节"
          % (args.top, total_used))
    print("-" * 74)
    print("%-34s %5s %10s %8s  %s" % ("函数", "块数", "总字节", "平均", "位置"))
    print("-" * 74)
    rows = sorted(agg.items(), key=lambda kv: -kv[1]["bytes"])
    for (fn, loc), v in rows[:args.top]:
        avg = v["bytes"] // max(v["cnt"], 1)
        print("%-34s %5d %10d %8d  %s"
              % (fn[:34], v["cnt"], v["bytes"], avg, loc))

    if unresolved:
        print("\n未解析地址（elf 不匹配 / 栈误判，共 %d 个，前 10）："
              % len(unresolved))
        for a, c in unresolved.most_common(10):
            print("   %-12s x%d" % (a, c))
        print("   提示：若绝大多数 Caller 都未解析，先核对 elf 是否与固件同批"
              "（nm 里 _app_heap_start 是否落在块地址区间）。")

    # 可靠性提示：Caller 落在 libc/汇编（只有函数名没有行号）时，
    # 它只是"直接分配者"，往往不是业务代码，必须再往上看一两层。
    fuzzy = [(k, v) for k, v in rows[:args.top]
             if k[1].startswith("s_lib_ver") or k[1].endswith(":?")]
    if fuzzy:
        print("\n注意：以下热点只有函数名、没有行号（libc/汇编实现），"
              "它们多半只是封装层：")
        for (fn, loc), v in fuzzy:
            print("   %-30s %d 块 / %d 字节" % (fn, v["cnt"], v["bytes"]))
        print("   建议加 --depth 2 或 --depth 3，用回溯栈再往上追一层，"
              "看真正的业务调用点。")

    # 4) 按地址区间提示内核/用户占比
    kcnt = sum(1 for b in used if classify_addr(b[0]) == "kernel")
    ucnt = sum(1 for b in used if classify_addr(b[0]) == "user")
    print("\n块分布: 内核 %d 块 / 用户 %d 块" % (kcnt, ucnt))

    # ---- elf 匹配硬校验（pitfalls #9）----
    # 某侧块全部解析失败、另一侧正常 = elf 用错了的典型特征。
    # 地址空间是重叠的（所有 app 都在 0x10000000+），用错 elf 时
    # addr2line 可能一个都解析不出，也可能偶尔给出貌似合理的名字；
    # 所以只能按"整侧解析率"判断，不能看单个地址。
    rc = 0
    for side, cnt in (("内核", kcnt), ("用户", ucnt)):
        if cnt == 0:
            continue
        ok = sum(1 for b in used
                 if classify_addr(b[0]) == ("kernel" if side == "内核" else "user")
                 and resolver.get(anchor(b)) is not None)
        rate = ok * 100 // cnt
        if rate < 50:
            print("\n" + "!" * 70)
            print("!! 【elf 可能用错】%s侧 %d 个块里只有 %d 个能解析出函数（%d%%）。"
                  % (side, cnt, ok, rate))
            print("!! 正常情况应 >80%。请核对：")
            print("!!   1) nm 该 elf | grep _app_heap_start（内核看 _heap_start）")
            print("!!   2) 与日志里块地址区间是否重合")
            print("!!   3) uname 版本 + 构建日期与 elf 是否一致")
            print("!! 在此之前，下表的函数名不可信。")
            print("!" * 70)
            rc = 3
    return rc


def parse_text(text):
    blocks = []
    for line in text.splitlines():
        line = line.replace("\b", "").rstrip()
        m = RE_BLOCK.match(line)
        if not m:
            continue
        stack = []
        if m.group("stack"):
            stack = [s.strip() for s in m.group("stack").split("<-") if s.strip()]
        blocks.append((m.group("blk"), m.group("stat"), m.group("len"),
                       m.group("chk"), m.group("caller"), stack))
    return blocks


def capture(host, port, command):
    """通过 MCP 串口服务发命令，用游标增量读完整输出"""
    try:
        import asyncio, json
        from mcp import ClientSession
        from mcp.client.sse import sse_client
    except ImportError:
        print("抓取模式需要 mcp 库：pip install mcp "
              "（或用 ~/.anyka-dev-mcp-venv/bin/python 运行）", file=sys.stderr)
        return None

    async def run():
        async with sse_client("http://%s:%d/sse" % (host, port)) as (r, w):
            async with ClientSession(r, w) as s:
                await s.initialize()
                d = json.loads("".join(
                    getattr(c, "text", "") for c in
                    (await s.call_tool("log_read", {"max_lines": 1})).content))
                cur = d.get("next_cursor", 0)
                await s.call_tool("dbg_send", {"command": command, "timeout": 5})
                await asyncio.sleep(8)
                d2 = json.loads("".join(
                    getattr(c, "text", "") for c in
                    (await s.call_tool("log_read",
                                       {"since_cursor": cur,
                                        "max_lines": 4000})).content))
                return "\n".join(l["text"] for l in d2.get("lines", []))

    try:
        return asyncio.run(run())
    except Exception as e:
        print("MCP 抓取失败: %s" % e, file=sys.stderr)
        return None


if __name__ == "__main__":
    sys.exit(main())
