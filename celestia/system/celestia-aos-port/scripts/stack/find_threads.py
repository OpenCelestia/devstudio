#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
find_threads.py - 线程清点（源码静态分析）

扫描指定源码目录（应用 demo / 中间件模块 / 驱动 / 内核），找出所有线程创建点，
梳理每条线程的：名字、入口函数、栈大小、优先级、创建位置、所属镜像(user/aos)。

支持的线程创建 API（本 SDK 实测归纳）：
  - ak_thread_create(id, func, arg, stack_size(字节), priority)     应用/中间件 (pthread 封装)
  - drv_thread_create(name, func, arg, stack_size(字节), priority)  驱动层 (aos_task_new_ext 封装)
  - aos_task_new_ext(task, name, func, arg, stack_size(字节), prio) 内核服务/驱动直调
  - krhino_task_create / krhino_task_dyn_create / krhino_cfs_task_create  内核内部
  - kthread_create / atbm_createThreadInternal 等 wifi 驱动私有封装

栈单位说明（重要）：
  - ak_thread_create / drv_thread_create / aos_task_new_ext 的 stack_size 参数单位是【字节】
  - 内核 krhino_* 的 stack_size 参数单位是【cpu_stack_t 字（=4 字节）】
    （见 pthread.c: pthread_attr_setstacksize 后 krhino_task_create(..., stacksize / sizeof(cpu_stack_t))）
  - 本脚本输出的栈大小统一换算为字节。

用法:
  python3 find_threads.py <src_dir> [--root <sdk_root>] [--json <out.json>]
  python3 find_threads.py apps/rtsp/src
  python3 find_threads.py platform/core_module/src
  python3 find_threads.py os/driver
"""

import os
import re
import sys
import json
import argparse

# ---------------------------------------------------------------- API 模式定义
# 每项: (正则, 参数组含义, 栈参数索引(0基), 单位, 线程名来源)
# name_from: 'literal' = 实参字面量; 'arg' = 传入变量名; 'entry' = 用入口函数名
API_PATTERNS = [
    # 应用/中间件: ak_thread_create(&tid, func, arg, STACK_SIZE, prio)
    (r'\bak_thread_create\s*\(', 'app', 3, 'byte', 'arg'),
    # 驱动: drv_thread_create("name", func, arg, 4*1024, DRV_THREAD_PRIO_LEVEL20) 栈在第4参
    (r'\bdrv_thread_create\s*\(', 'drv', 3, 'byte', 'literal'),
    # 内核 aos 封装: aos_task_new_ext(&task, "name", func, arg, size, prio) 栈在第5参
    (r'\baos_task_new_ext\s*\(', 'aos', 4, 'byte', 'literal'),
    # 内核 rhino 直调（栈单位为字）
    (r'\bkrhino_task_create\s*\(', 'krhino', 6, 'word', 'literal'),
    (r'\bkrhino_task_dyn_create\s*\(', 'krhino', 5, 'word', 'literal'),
    (r'\bkrhino_cfs_task_create\s*\(', 'krhino', 5, 'word', 'literal'),
    (r'\bkrhino_cfs_task_dyn_create\s*\(', 'krhino', 4, 'word', 'literal'),
    (r'\bkrhino_utask_create\s*\(', 'utask', 5, 'word', 'literal'),
    # 驱动私有封装（栈大小在封装内部, 此处仅记录调用点）
    (r'\bkthread_create\s*\(', 'priv', 0, 'byte', 'literal'),
    (r'\batbm_createThread(?:Internal)?\s*\(', 'priv', 0, 'byte', 'literal'),
]

# 按 API 名称区分的注释正则, 防止误匹配（如 ak_thread_create_ex）
API_COMPILE = [(re.compile(p), kind, stack_idx, unit, name_kind) for p, kind, stack_idx, unit, name_kind in API_PATTERNS]

# 调用点定位: 先用宽松正则找 "api(" 起点, 再做括号平衡提取完整参数串
CALL_NAME_RE = re.compile(r'\b([A-Za-z_][A-Za-z0-9_]*)\s*\(')

def extract_calls(text, api_names):
    """找出 text 中所有 api_names 内的调用, 返回 [(api, args_str, start_offset)]"""
    out = []
    for m in CALL_NAME_RE.finditer(text):
        api = m.group(1)
        if api not in api_names:
            continue
        # 括号平衡: 从 '(' 开始扫描
        i = m.end() - 1  # 指向 '('
        depth = 0
        in_str = False
        end = None
        n = len(text)
        while i < n:
            c = text[i]
            if in_str:
                if c == '\\':
                    i += 2
                    continue
                if c == '"':
                    in_str = False
            else:
                if c == '"':
                    in_str = True
                elif c == '(':
                    depth += 1
                elif c == ')':
                    depth -= 1
                    if depth == 0:
                        end = i
                        break
            i += 1
        if end is not None:
            out.append((api, text[m.end():end], m.start()))
    return out

# 需要匹配的 API 名集合
API_NAMES = set()
for p, kind, idx, unit, nk in API_COMPILE:
    m = p.pattern
    if m.startswith(r'\b'):
        m = m[2:]  # 去掉前导 \b
    API_NAMES.add(m.rstrip(r'\s*(').rstrip('*'))  # 去掉尾部 \s*\(

# ---------------------------------------------------------------- 常量求解
# 宏定义缓存: name -> value(int 或 str)
MACRO_CACHE = {}
MACRO_DEF_RE = re.compile(r'^\s*#\s*define\s+([A-Za-z_][A-Za-z0-9_]*)\s+(.+?)\s*(//.*)?$', re.M)

def load_macros(src_dirs):
    """预扫描目录中所有头文件/源文件的 #define, 供栈大小宏求解（如 ANYKA_THREAD_MIN_STACK_SIZE）。
    注意: 同名宏多处定义时(如 RTC_STACK_SIZE 在 rtc.c=2048 / rtc_dev_drv.c=1024),
    C 预处理器以编译单元内文件自身/其 include 链为准。此处扫描顺序为 os.walk, 无法保证
    与 include 顺序一致, 因此调用点解析时先用【本文件内宏】(scan_file 内实现), 缓存仅兜底。"""
    for d in src_dirs:
        for root, _dirs, files in os.walk(d):
            for fn in files:
                if fn.endswith(('.h', '.hpp', '.c', '.cc')):
                    try:
                        with open(os.path.join(root, fn), 'r', encoding='utf-8', errors='ignore') as f:
                            text = f.read()
                    except OSError:
                        continue
                    for m in MACRO_DEF_RE.finditer(text):
                        name, val = m.group(1), m.group(2)
                        if name not in MACRO_CACHE:
                            MACRO_CACHE[name] = val

NUM_RE = re.compile(r'^[-+]?0[xX][0-9a-fA-F]+|[-+]?[0-9]+')

def eval_expr(expr):
    """安全求解数值表达式（支持 100*1024、(32*1024)、0x100、宏展开、简单算术）"""
    if expr is None:
        return None, None
    expr = expr.strip()
    # 去掉尾注释与强制转换
    expr = re.sub(r'//.*$', '', expr).strip()
    expr = re.sub(r'\(\s*(unsigned|int|size_t|long)\s*\)', '', expr)
    # 宏展开（最多 3 层）
    for _ in range(3):
        def repl(mm):
            n = mm.group(0)
            if n in MACRO_CACHE:
                v = MACRO_CACHE[n]
                v = re.sub(r'//.*$', '', v).strip()
                return '(' + v + ')'
        new = re.sub(r'\b[A-Z_][A-Z0-9_]{2,}\b', repl, expr)
        if new == expr:
            break
        expr = new
    # 1) 带大小写后缀的整数字面量（4096U / 0x100UL）→ 直接取值
    m = re.fullmatch(r'\s*([-+]?0[xX][0-9a-fA-F]+(?:[uU][lL]{0,2})?|[-+]?[0-9]+(?:[uU][lL]{0,2})?)\s*', expr)
    if m:
        try:
            val = int(m.group(1).rstrip('uUlL'), 0)
            return (val, expr) if val > 0 else (None, expr)  # 负数/0 栈大小视为无效
        except ValueError:
            pass
    # 2) 纯算术（数字+运算符+括号, 含十六进制算术如 0x2000+1024）
    if re.fullmatch(r'[\s0-9xXa-fA-F+\-*()/]+', expr):
        try:
            val = eval(expr)  # noqa: S307 - 表达式已白名单校验
            return (int(val), expr) if val > 0 else (None, expr)  # 负数/0 栈大小视为无效
        except Exception:
            pass
    # 3) 其余含标识符的表达式 → 视为变量（如 runtime 变量 stack_size），交上层处理;
    #    禁止从标识符中间抽数字（曾把入口名 anylink_nl80211_task 里的 80211 误当栈大小）
    return None, expr

# ---------------------------------------------------------------- 参数切分
def split_args(s):
    """按顶层逗号切分参数串, 处理嵌套括号/字符串"""
    args, depth, cur, i = [], 0, '', 0
    in_str = False
    while i < len(s):
        c = s[i]
        if in_str:
            cur += c
            if c == '\\':
                cur += s[i+1] if i + 1 < len(s) else ''
                i += 2
                continue
            if c == '"':
                in_str = False
        else:
            if c == '"':
                in_str = True
                cur += c
            elif c == '(':
                depth += 1
                cur += c
            elif c == ')':
                depth -= 1
                cur += c
            elif c == ',' and depth == 0:
                args.append(cur.strip())
                cur = ''
            else:
                cur += c
        i += 1
    if cur.strip():
        args.append(cur.strip())
    return args

# ---------------------------------------------------------------- 调用点提取
def scan_file(path, src_dirs):
    try:
        with open(path, 'r', encoding='utf-8', errors='ignore') as f:
            text = f.read()
    except OSError:
        return []
    # 本文件内宏优先(同名宏多处定义时, C 编译单元内文件自身 #define 生效):
    # 备份全局缓存 → 覆盖为本文件定义 → 解析 → 还原
    local_overrides = {}
    for m in MACRO_DEF_RE.finditer(text):
        local_overrides[m.group(1)] = m.group(2)
    saved = dict(MACRO_CACHE)
    MACRO_CACHE.update(local_overrides)
    out = []
    for api, args_str, pos in extract_calls(text, API_NAMES):
        args = split_args(args_str)
        # 找到对应 API 定义
        ent = next((e for e in API_COMPILE if e[0].pattern == r'\b' + api + r'\s*\('), None)
        if ent is None or len(args) <= ent[2]:
            continue
        kind, sidx, unit, name_kind = ent[1], ent[2], ent[3], ent[4]
        raw = args[sidx]
        val, expr = eval_expr(raw)
        line = text.count('\n', 0, pos) + 1
        # 线程名: 优先字面量, 其次入口函数名
        name = ''
        if name_kind == 'literal' and args:
            n0 = args[0]
            sm = re.match(r'^"([^"]*)"', n0)
            if sm:
                name = sm.group(1)
            else:
                # aos_task_new_ext(&t, "name", ...) 名在第 2 参
                if len(args) > 1:
                    sm2 = re.match(r'^"([^"]*)"', args[1])
                    if sm2:
                        name = sm2.group(1)
        if not name:
            entry = args[1] if len(args) > 1 else ''
            name = entry.lstrip('&() ')
        # 入口函数
        entry_idx = 1 if kind in ('app', 'drv', 'aos', 'priv') else None
        if kind == 'aos':
            entry_idx = 2
        entry = ''
        if entry_idx is not None and len(args) > entry_idx:
            entry = args[entry_idx].strip()
        out.append({
            'file': path,
            'line': line,
            'api': api,
            'kind': kind,
            'name': name,
            'entry': entry,
            'stack_raw': raw,
            'stack_bytes': val * 4 if (val is not None and unit == 'word') else val,
            'stack_src': 'word' if unit == 'word' else 'byte',
            'prio_raw': args[-1] if len(args) > 1 else '',
        })
    MACRO_CACHE.clear()
    MACRO_CACHE.update(saved)
    return out

# ---------------------------------------------------------------- 所属镜像推断
def guess_image(path):
    p = path.replace('\\', '/')
    if '/os/driver/' in p:
        return 'aos(内核镜像/驱动)'
    if '/os/kernel/' in p:
        return 'aos(内核镜像/内核)'
    if '/platform/' in p:
        return 'user(应用镜像/中间件)'
    if '/apps/' in p or '/sample' in p:
        return 'user(应用镜像/应用)'
    return 'user'

# ---------------------------------------------------------------- 主流程
def main():
    ap = argparse.ArgumentParser(description='SDK 线程清点工具')
    ap.add_argument('src_dir', help='要扫描的源码目录(可多个, 逗号分隔)')
    ap.add_argument('--root', default=None, help='SDK 根目录(默认自动向上找 workbench)')
    ap.add_argument('--json', default=None, help='输出 JSON 路径')
    args = ap.parse_args()

    dirs = [d.strip() for d in args.src_dir.split(',') if d.strip()]
    dirs = [os.path.abspath(d) for d in dirs]

    # 宏求解需要连带头文件目录
    macro_dirs = list(dirs)
    root = args.root
    if root is None:
        root = os.getcwd()
        for d in dirs:
            cur = d
            for _ in range(4):
                if os.path.isdir(os.path.join(cur, 'workbench')):
                    root = cur
                    break
                cur = os.path.dirname(cur)
    # 头文件目录: include / include_inner / 同目录 .h
    for extra in ('include', 'include_inner'):
        for sub in ('platform/core_module',):
            p = os.path.join(root, sub, extra)
            if os.path.isdir(p):
                macro_dirs.append(p)

    load_macros(macro_dirs)

    results = []
    seen = set()
    for d in dirs:
        for root_dir, _dirs, files in os.walk(d):
            for fn in files:
                if not fn.endswith(('.c', '.cpp', '.cc')):
                    continue
                p = os.path.join(root_dir, fn)
                key = os.path.realpath(p)
                if key in seen:
                    continue
                seen.add(key)
                results.extend(scan_file(p, dirs))

    # 输出
    def sort_key(t):
        return (t['file'], t['line'])

    results.sort(key=sort_key)
    print('#' * 100)
    print('线程清点结果: %d 个创建点  |  扫描目录: %s' % (len(results), ', '.join(dirs)))
    print('#' * 100)
    for t in results:
        img = guess_image(t['file'])
        sz = t['stack_bytes']
        sz_str = ('%d B (%.1f KB)' % (sz, sz / 1024)) if sz else '非字面量(%s)' % t['stack_raw'][:40]
        print('[%-6s] %-22s entry=%-28s stack=%-22s prio=%-14s %s:%d' % (
            t['kind'], t['name'][:22], t['entry'][:28], sz_str, t['prio_raw'][:14], t['file'], t['line']))

    if args.json:
        data = {'threads': results, 'scan_dirs': dirs}
        with open(args.json, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        print('\nJSON 已写入: %s' % args.json)

if __name__ == '__main__':
    main()
