#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
stack_scan.py - 栈深静态扫描（ELF 调用图分析）

原理：
  1. 反汇编 ELF（objdump -d），解析每个函数的栈帧（push 寄存器 + sub sp 立即数）
  2. 提取调用边：bl 直接调用 + blx 寄存器间接调用（-mlong-calls 下通过文字池
     ldr rX,[pc,#imm] -> .word 函数地址 解析）
  3. 从每条线程的入口函数出发做记忆化 DFS，计算最大调用链栈深
  4. 结合 find_threads.py 的线程清点（栈大小），输出每线程: 栈大小 / 最大栈深 / 余量 / 最深调用链

镜像模型（本 SDK 双空间 MMU 架构）：
  - user.elf: 应用 + 中间件。pthread 线程的应用栈 = ak_thread_create 的 stack_size
  - aos.elf:  内核 + 驱动。驱动线程单栈 = drv_thread_create 的 stack_size
  - pthread 线程的内核栈 = PTHREAD_KERNEL_STACK_SIZE（uspace_lib/posix/pthread.c 固定 6144B），
    其内核侧最深路径由内核镜像的 syscall 路径决定（对所有 pthread 线程相同）

用法:
  python3 stack_scan.py --elf user.elf --threads threads.json --image user
  python3 stack_scan.py --elf aos.elf --threads threads.json --image aos [--syscall-depth]
"""

import os
import re
import sys
import json
import argparse
from collections import defaultdict

# ---------------------------------------------------------------- 反汇编解析
FUNC_HDR_RE = re.compile(r'^([0-9a-fA-F]+) <(.+)>:$')
INSN_RE = re.compile(r'^\s*([0-9a-fA-F]+):\s+([0-9a-fA-F ]+)\s+(.*)$')
PUSH_RE = re.compile(r'\bpush\s+\{([^}]+)\}')
VPUSH_RE = re.compile(r'\bvpush\s+\{([^}]+)\}')
SUBSP_RE = re.compile(r'\bsub\s+sp, sp, #(0x[0-9a-fA-F]+|\d+)')
LDR_PC_RE = re.compile(r'\bldr\s+(r\d+), \[pc, #(0x[0-9a-fA-F]+|\d+)\]')
WORD_RE = re.compile(r'^\s*([0-9a-fA-F]+):\s+([0-9a-fA-F]+)\s+\.word\s+0x([0-9a-fA-F]+)')
BL_RE = re.compile(r'\bblx?\s+([0-9a-fA-F]+)\s*<([^>]+)>')
BLX_REG_RE = re.compile(r'\bblx\s+(r\d+)')
B_TAIL_RE = re.compile(r'^b(?:eq|ne|cs|cc|mi|pl|vs|vc|hi|ls|ge|lt|gt|le|al)?\s+([0-9a-fA-F]+)\s*<([^>]+)>')
THUMB_BL_RE = re.compile(r'\bbl(?:x)?\s+([0-9a-fA-F]+)\b')

def parse_int(s):
    return int(s, 16) if s.lower().startswith('0x') else int(s, 0)

def disassemble(elf, objdump):
    """反汇编整个 ELF, 返回 (funcs, pool_words)
    funcs: {addr: {'name':, 'frame':, 'callees': set(addr), 'indirect': n}}
    pool_words: {addr: value}  (.word 字面量池)
    两遍解析: 第一遍收集全部文字池字与函数头, 第二遍解析指令(调用边/栈帧)。
    原因: blx 引用的文字池通常在函数体之后, 单遍流式处理时池值尚未入表。"""
    cmd = [objdump, '-d', elf]
    try:
        import subprocess
        out = subprocess.run(cmd, capture_output=True, text=True, errors='ignore').stdout
    except OSError as e:
        sys.exit('objdump 执行失败: %s' % e)

    # ---- 第一遍: 收集文字池 + 函数头
    pool_words = {}
    func_heads = []   # (addr, name)
    lines = out.splitlines()
    for line in lines:
        wm = WORD_RE.match(line)
        if wm:
            pool_words[int(wm.group(1), 16)] = int(wm.group(3), 16)
            continue
        fm = FUNC_HDR_RE.match(line)
        if fm:
            func_heads.append((int(fm.group(1), 16), fm.group(2)))
    func_addrs = set(a for a, _n in func_heads)

    # ---- 第二遍: 逐函数解析
    funcs = {}
    head_iter = iter(func_heads)
    cur = None
    cur_addr = None
    last_ldr = {}         # reg -> 文字池地址
    pending_indirect = [] # (func_addr, pool_addr_or_None) 延后解析

    for line in lines:
        m = FUNC_HDR_RE.match(line)
        if m:
            cur_addr = int(m.group(1), 16)
            cur = {'name': m.group(2), 'frame': 0, 'callees': set(),
                   'indirect': 0, 'has_indirect': False, 'prologue_done': False}
            funcs[cur_addr] = cur
            last_ldr = {}
            continue
        if cur is None:
            continue
        if WORD_RE.match(line):
            continue  # 文字池行, 第一遍已处理
        im = INSN_RE.match(line)
        if not im:
            continue
        text = im.group(3)

        # ---- 栈帧计算（序言部分: push/sub sp 在第一条调用之前）
        if not cur['prologue_done']:
            pm = PUSH_RE.search(text)
            if pm:
                regs = [r.strip() for r in pm.group(1).split(',') if r.strip()]
                cur['frame'] += 4 * len(regs)
            vm = VPUSH_RE.search(text)
            if vm:
                regs = [r.strip() for r in vm.group(1).split(',') if r.strip()]
                cur['frame'] += 8 * len(regs)
            sm = SUBSP_RE.search(text)
            if sm:
                cur['frame'] += parse_int(sm.group(1))
            if BLX_REG_RE.search(text) or BL_RE.search(text) or re.search(r'\bpop\s+\{', text) \
                    or re.match(r'^b\s', text):
                cur['prologue_done'] = True

        # ---- ldr 文字池追踪
        lm = LDR_PC_RE.search(text)
        if lm:
            reg = lm.group(1)
            pc = int(im.group(1), 16) + 8  # ARM: PC = 当前指令 + 8
            pool_addr = pc + parse_int(lm.group(2))
            last_ldr[reg] = pool_addr
            continue

        # ---- 直接调用 bl <addr>
        bm = BL_RE.search(text)
        if bm:
            target = int(bm.group(1), 16)
            cur['callees'].add(target)
            continue

        # ---- 间接调用 blx <reg>
        brm = BLX_REG_RE.search(text)
        if brm:
            reg = brm.group(1)
            cur['indirect'] += 1
            if reg in last_ldr:
                pending_indirect.append((cur_addr, last_ldr[reg]))
            else:
                cur['has_indirect'] = True
            continue

        # ---- 尾跳转: 仅无条件 b <addr>(ARM 条件分支 bcc/bne 等不是调用)
        tb = re.match(r'^b\s+([0-9a-fA-F]+)\s*<([^>]+)>', text)
        if tb:
            target = int(tb.group(1), 16)
            if target != cur_addr:
                cur['callees'].add(target)

    # ---- 延后解析间接调用(文字池已完整)
    for faddr, pool_addr in pending_indirect:
        f = funcs[faddr]
        val = pool_words.get(pool_addr)
        if val is not None and val in funcs:
            f['callees'].add(val)
        else:
            f['has_indirect'] = True
    return funcs, pool_words

# panic/异常处理函数名单: 这些路径只在系统出错时执行, 不代表正常运行栈深。
# 剪掉后得到"业务最深路径"; 不剪得到"含 panic 的绝对最深路径"。
PANIC_FUNCS = {
    'debug_fatal_error', 'panic_goto_cli', 'cli_main_panic', 'k_panic',
    'krhino_fatal_error', 'cpu_exception_handler', 'do_data_abort',
    'do_prefetch_abort', 'panic', 'assert_failed', 'krhino_task_fatal',
}

# 打印/格式化函数入口: 子树是 newlib 格式化开销(≈2.5~4KB), 多数只在线程的
# 错误/清理分支被调用。计算"业务路径栈深"时把其视为叶子剪掉(保留自身帧)。
PRINT_FUNCS = {
    'ak_print', 'ak_print_normal', 'ak_print_error', 'ak_print_notice',
    'ak_print_debug', 'ak_print_color',
    'ulog_printk', 'printk', 'printf', 'vprintf', 'puts',
    'vsnprintf', 'snprintf', 'sprintf', 'fprintf',
}

def risk_qualifier(size, depth, biz):
    """溢出风险成因细分: 业务路径本身超栈 vs 错误/打印分支超栈。
    biz 为剪掉打印子树后的业务路径栈深; 无打印分支或未计算返回 ''。"""
    if biz is None or biz >= depth:
        return ''
    if biz > size:
        return '(业务路径即溢出)'
    if biz > size * 0.9:
        return '(业务近满+打印分支)'
    return '(错误/打印分支)'

# ---------------------------------------------------------------- 最大栈深计算
def compute_max_depth(funcs, entry_addr, prune_panic=True, prune_print=False):
    """从入口起计算最大栈深（帧之和, 不含被中断的延迟; 环路安全, 记忆化）。
    prune_panic=True 时把 PANIC_FUNCS 子树剪掉（业务栈深）。
    prune_print=True 时把 PRINT_FUNCS 子树剪掉, 得到不含错误/打印分支的
    "正常业务路径"栈深（打印函数自身帧保留, 其调用链不计）。
    返回 (max_depth, deepest_chain, meta)"""
    memo = {}          # addr -> (depth, chain_tuple, meta)
    recursion_set = set()

    def dfs(addr, path):
        f = funcs.get(addr)
        if f is None:
            return 0, (), {}
        if prune_panic and f['name'] in PANIC_FUNCS:
            return 0, (), {}
        if prune_print and f['name'] in PRINT_FUNCS:
            return f['frame'], (), {}
        if addr in path:
            recursion_set.add(addr)
            return 0, (), {'cycle': True}
        if addr in memo:
            d, ch, mt = memo[addr]
            return d, ch, dict(mt)

        my = f['frame']
        best_d, best_ch, best_mt = 0, (), {}
        for c in sorted(f['callees']):
            d, ch, mt = dfs(c, path | {addr})
            if d > best_d:
                best_d, best_ch, best_mt = d, ch, mt
        meta = dict(best_mt)
        if f['has_indirect']:
            meta['indirect'] = True
        if meta.get('cycle') or addr in recursion_set:
            meta['cycle'] = True
        total = my + best_d
        chain = (addr,) + best_ch
        memo[addr] = (total, chain, meta)
        return total, chain, meta

    depth, chain, meta = dfs(entry_addr, set())
    return depth, list(chain), meta

# ---------------------------------------------------------------- 线程清单加载
def load_threads(path, image):
    with open(path, 'r', encoding='utf-8') as f:
        data = json.load(f)
    out = []
    for t in data.get('threads', []):
        kind = t.get('kind', '')
        if image == 'user' and kind not in ('app', 'utask'):
            continue
        if image == 'aos' and kind in ('app',):
            continue
        out.append(t)
    return out

def build_symtab(funcs):
    by_name = {}
    for a, f in funcs.items():
        by_name.setdefault(f['name'], a)
    return by_name

# ---------------------------------------------------------------- 报告
def fmt_chain(funcs, chain, max_frames=10):
    parts = []
    for a in chain[:max_frames]:
        f = funcs.get(a)
        parts.append('%s(%d)' % (f['name'] if f else hex(a), f['frame'] if f else 0))
    if len(chain) > max_frames:
        parts.append('...(+%d 帧)' % (len(chain) - max_frames))
    return ' -> '.join(parts)

def main():
    ap = argparse.ArgumentParser(description='栈深静态扫描')
    ap.add_argument('--elf', required=True, help='ELF 路径(user.elf / aos.elf)')
    ap.add_argument('--threads', required=True, help='find_threads.py 输出的 JSON')
    ap.add_argument('--image', choices=['user', 'aos'], required=True)
    ap.add_argument('--objdump', default='/opt/arm-aos-eabi-reentsmall/bin/arm-none-eabi-objdump')
    ap.add_argument('--kernel-stack', type=int, default=6144,
                    help='pthread 线程内核栈大小(字节), 默认 6144')
    ap.add_argument('--kstack-depth', type=int, default=None,
                    help='pthread 内核栈静态深(字节, 通常传 aos.elf do_syscall 最深业务路径); '
                         '不传则内核栈列只给大小不给深度')
    ap.add_argument('--json', default=None, help='输出 JSON')
    ap.add_argument('--json-out', dest='json_out', default=None, help='输出 JSON 路径(同 --json)')
    args = ap.parse_args()
    if args.json_out:
        args.json = args.json_out

    print('反汇编 %s ...' % args.elf)
    funcs, pool_words = disassemble(args.elf, args.objdump)
    symtab = build_symtab(funcs)
    print('函数数: %d, 文字池字数: %d' % (len(funcs), len(pool_words)))

    threads = load_threads(args.threads, args.image)
    print('待分析线程: %d' % len(threads))

    def mk_row(t, ename, size, depth, chain, status, notes, biz_depth=None, biz_chain=None):
        """构造一行, 拆分应用栈(U)与内核栈(K)两组列。
        - user 镜像: U 栈 = ak_thread_create 指定; K 栈 = pthread 固定 6144B,
          深度用 --kstack-depth (do_syscall 静态近似, 所有 pthread 共用)。
        - aos 镜像: 驱动线程单栈, 全部记在 K 列, U 列为空。
        biz_depth = 正常业务路径栈深(剪掉打印子树), 供"溢出风险"行输出
        业务/错误分支双值（如 304/3736）。"""
        notes = notes or []
        row = {
            'name': t.get('name', ''), 'entry': ename, 'file': t['file'], 'line': t['line'],
            'status': status + ((';' + ';'.join(notes)) if notes else ''),
            'chain': [funcs[a]['name'] for a in chain if a in funcs] if chain else [],
        }
        if args.image == 'user':
            row.update({
                'ustack_bytes': size,
                'ustack_depth': depth,
                'ustack_headroom': (size - depth) if (size is not None and depth is not None) else None,
                'kstack_bytes': args.kernel_stack,
                'kstack_depth': args.kstack_depth,
                'kstack_headroom': (args.kernel_stack - args.kstack_depth)
                                   if (args.kstack_depth is not None) else None,
            })
        else:
            row.update({
                'ustack_bytes': None, 'ustack_depth': None, 'ustack_headroom': None,
                'kstack_bytes': size, 'kstack_depth': depth,
                'kstack_headroom': (size - depth) if (size is not None and depth is not None) else None,
            })
        row.update({'biz_depth': biz_depth, 'biz_chain':
                    ([funcs[a]['name'] for a in biz_chain if a in funcs] if biz_chain else [])})
        return row

    rows = []
    for t in threads:
        entry = t.get('entry', '')
        size = t.get('stack_bytes')
        # 清理入口名: 变量形式 ps_ctrl[dev].ps_fun_thread / &func / (void*)func
        ename = entry.strip().lstrip('&() ').replace('(void *)', '')
        ename = re.sub(r'^\(.*\)\s*', '', ename)
        if '[' in ename or '.' in ename:
            rows.append(mk_row(t, entry, size, None, [], '入口为函数指针变量, 需人工确认赋值', []))
            continue
        addr = symtab.get(ename)
        if addr is None:
            rows.append(mk_row(t, entry, size, None, [], 'ELF 中未找到入口符号', []))
            continue
        depth, chain, meta = compute_max_depth(funcs, addr)
        status = 'OK'
        notes = []
        if meta.get('indirect'):
            notes.append('链上有未解析间接调用(深度可能低估)')
        if meta.get('cycle'):
            notes.append('调用图含环(递归), 深度为近似值')
        # 状态判定按当前镜像的栈列 (user→U列, aos→K列)
        sz_col = size if args.image == 'user' else size
        dp_col = depth
        biz_depth, biz_chain = None, None
        qual = ''
        if sz_col is not None and dp_col is not None:
            head = sz_col - dp_col
            if dp_col > sz_col:
                status = '溢出风险!'
                # 溢出时区分成因: 再算一次"剪掉打印子树"的业务路径深
                biz_depth, biz_chain, _ = compute_max_depth(funcs, addr, prune_print=True)
                qual = risk_qualifier(sz_col, dp_col, biz_depth)
                status += qual
            elif head < sz_col * 0.1:
                status = '余量不足(<10%)'
        rows.append(mk_row(t, ename, size, depth, chain, status, notes,
                           biz_depth, biz_chain))

    # 输出报告: U=应用栈 K=内核栈, 每组 大小/深/余量 三列
    # 深度列: 溢出风险行在溢出列输出 业务/最深 双值（如 304/3736, 仅供参考）
    def fmt(v):
        return ('%d' % v) if v is not None else '-'

    ovf_col = 'u' if args.image == 'user' else 'k'  # 溢出判定所在列

    def fmt_d(r, which):
        """which='u': 深度列值来自 r['ustack_depth']; 'k': 来自 kstack_depth。
        溢出行且为溢出列时, 输出 业务路径/最深路径 双值。
        仅当 业务<最深 时显示双值: 调用图含环时业务值可能不低于最深值
        （遍历次序差异）, 此时只显示单值, 避免 a/b 且 a>b 的矛盾输出。"""
        v = r['ustack_depth'] if which == 'u' else r['kstack_depth']
        if v is None:
            return '-'
        if which == ovf_col and r.get('biz_depth') is not None and r['biz_depth'] < v:
            return '%d/%d' % (r['biz_depth'], v)
        return '%d' % v
    print('=' * 140)
    print('%-24s %-26s | %10s %12s %10s | %10s %12s %10s | %s' % (
        '线程/入口', '创建位置',
        'U栈大小', 'U栈深', 'U余量', 'K栈大小', 'K栈深', 'K余量', '状态'))
    print('-' * 140)
    for r in sorted(rows, key=lambda x: ((x['ustack_depth'] or x['kstack_depth']) is None,
                                         -((x['ustack_depth'] or x['kstack_depth']) or 0))):
        loc = '%s:%d' % (os.path.relpath(r['file']), r['line'])
        print('%-24s %-26s | %10s %12s %10s | %10s %12s %10s | %s' % (
            r['name'][:24], loc[:26],
            fmt(r['ustack_bytes']), fmt_d(r, 'u'), fmt(r['ustack_headroom']),
            fmt(r['kstack_bytes']), fmt_d(r, 'k'), fmt(r['kstack_headroom']),
            r['status']))
        if r['chain']:
            print('%64s%s' % ('', '链: ' + ' -> '.join(r['chain'][:8]) + (' ...' if len(r['chain']) > 8 else '')))
    print('=' * 140)

    if args.json:
        with open(args.json, 'w', encoding='utf-8') as f:
            json.dump({'elf': args.elf, 'image': args.image, 'threads': rows}, f, ensure_ascii=False, indent=1)
        print('JSON 已写入: %s' % args.json)

if __name__ == '__main__':
    main()
