#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
run_stack_scan.py - 栈深静态扫描编排入口（对任意应用通用）

一次完成:
  1. find_threads.py 源码清点（应用 src + 中间件 src + 驱动 + 内核, 目录可任选）
  2. stack_scan.py 分析 user.elf（应用线程的应用栈）
  3. stack_scan.py 分析 aos.elf（驱动/内核线程 + 系统任务）
  4. pthread 线程的内核栈深: 用 aos.elf 中 do_syscall 最深业务路径近似
     （pthread 内核栈固定 6144B, 来自 uspace_lib/posix/pthread.c）
  5. 汇总报告（Markdown + JSON）

用法:
  python3 run_stack_scan.py --app-src apps/rtsp/src \
      --elf-user apps/rtsp/src/onvif_rtsp_demo_av130_svp2.elf \
      --out /tmp/stack_report
  python3 run_stack_scan.py --app-src platform/core_module/sample/vi \
      --elf-user <vi_sample.elf> ...     # 换任何应用同样用法

可选参数:
  --mw-src   platform/core_module/src (默认, 逗号分隔多个)
  --drv-src  os/driver (默认)
  --kern-src os/kernel (默认)
  --elf-aos  workbench/workspace/image/aos.elf (默认)
"""

import os
import sys
import json
import argparse
import subprocess

HERE = os.path.dirname(os.path.abspath(__file__))
PY = sys.executable or 'python3'

def run(cmd, desc):
    print('==> ' + desc)
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        print(r.stdout[-3000:])
        print(r.stderr[-2000:])
        sys.exit('%s 失败' % desc)
    return r.stdout

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--app-src', required=True, help='应用源码目录(必填)')
    ap.add_argument('--elf-user', required=True, help='应用镜像 ELF')
    ap.add_argument('--mw-src', default='platform/core_module/src,platform/ext_module/src',
                    help='中间件源码目录, 逗号分隔 (默认 core_module+ext_module, 应用线程多出自 ext_module)')
    ap.add_argument('--drv-src', default='os/driver', help='驱动源码目录')
    ap.add_argument('--kern-src', default='os/kernel', help='内核源码目录')
    ap.add_argument('--elf-aos', default='workbench/workspace/image/aos.elf', help='内核镜像 ELF')
    ap.add_argument('--objdump', default='/opt/arm-aos-eabi-reentsmall/bin/arm-none-eabi-objdump')
    ap.add_argument('--out', default='/tmp/stack_scan_report', help='报告输出目录')
    args = ap.parse_args()

    root = os.getcwd()
    # 所有路径转绝对
    def ab(p):
        return p if os.path.isabs(p) else os.path.join(root, p)
    app_src = ab(args.app_src)
    elf_user = ab(args.elf_user)
    elf_aos = ab(args.elf_aos)
    mw = [ab(x) for x in args.mw_src.split(',') if x.strip()]
    drv = ab(args.drv_src)
    kern = ab(args.kern_src)
    outdir = ab(args.out)
    os.makedirs(outdir, exist_ok=True)

    # ---------- 1. 线程清点
    threads_json = os.path.join(outdir, 'threads.json')
    dirs = ','.join([app_src] + mw)
    run([PY, os.path.join(HERE, 'find_threads.py'), dirs,
         '--root', root, '--json', threads_json], '线程清点(应用+中间件)')

    drv_json = os.path.join(outdir, 'threads_drv.json')
    run([PY, os.path.join(HERE, 'find_threads.py'), drv,
         '--root', root, '--json', drv_json], '线程清点(驱动)')

    kern_json = os.path.join(outdir, 'threads_kern.json')
    run([PY, os.path.join(HERE, 'find_threads.py'), kern,
         '--root', root, '--json', kern_json], '线程清点(内核)')

    # ---------- 2/3. 先算 pthread 内核栈深(do_syscall), 再跑两个镜像分析
    sys.path.insert(0, HERE)
    import stack_scan as ss
    funcs_aos, _ = ss.disassemble(elf_aos, args.objdump)
    byname = {}
    for a, f in funcs_aos.items():
        byname.setdefault(f['name'], a)
    sc_depth, sc_chain, meta = 0, [], {}
    if 'do_syscall' in byname:
        sc_depth, sc_chain, meta = ss.compute_max_depth(funcs_aos, byname['do_syscall'])
    kdepth_arg = ['--kstack-depth', str(sc_depth)] if sc_depth else []

    # ---------- 2. user.elf 应用线程栈深(U/K 双栈)
    user_json = os.path.join(outdir, 'stack_user.json')
    run([PY, os.path.join(HERE, 'stack_scan.py'),
         '--elf', elf_user, '--threads', threads_json, '--image', 'user',
         '--objdump', args.objdump, '--json-out', user_json] + kdepth_arg, '应用线程栈深(user.elf, U/K双栈)')

    # ---------- 3. aos.elf 驱动线程栈深(单栈记 K 列)
    aos_json = os.path.join(outdir, 'stack_aos.json')
    run([PY, os.path.join(HERE, 'stack_scan.py'),
         '--elf', elf_aos, '--threads', drv_json, '--image', 'aos',
         '--objdump', args.objdump, '--json-out', aos_json], '驱动线程栈深(aos.elf, 记K列)')

    # ---------- 4. 内核镜像系统任务（idle/timer/workqueue/dyn_mem 等, 符号直查）
    sys_tasks = [
        # (名称, 入口符号, 栈大小字节, 栈配置来源)
        ('idle_task',   'idle_task',        512*4, 'RHINO_CONFIG_IDLE_TASK_STACK_SIZE=512字'),
        ('timer_task',  'timer_task',       384*4, 'RHINO_CONFIG_TIMER_TASK_STACK_SIZE=384字'),
        ('workqueue',   'worker_task',      512*4, 'RHINO_CONFIG_WORKQUEUE_STACK_SIZE=512字'),
        ('dyn_mem_proc','dyn_mem_proc_task', 512*4, 'RHINO_CONFIG_K_DYN_TASK_STACK=512字'),
    ]

    # 系统任务栈深
    sys_rows = []
    for name, entry, size, src in sys_tasks:
        a = byname.get(entry)
        if a is None:
            sys_rows.append({'name': name, 'entry': entry, 'stack_bytes': size,
                             'max_depth': None, 'headroom': None,
                             'status': 'aos.elf 中未找到符号 %s' % entry, 'chain': []})
            continue
        d, ch, mt = ss.compute_max_depth(funcs_aos, a)
        # 业务路径深(剪掉打印子树), 供溢出行输出 业务/最深 双值
        biz, biz_ch, _ = ss.compute_max_depth(funcs_aos, a, prune_print=True)
        notes = []
        if mt.get('indirect'): notes.append('含未解析间接调用')
        if mt.get('cycle'): notes.append('调用图含环')
        head = size - d
        st = 'OK'
        if head < size * 0.1: st = '余量不足(<10%)'
        if d > size: st = '溢出风险!'
        sys_rows.append({'name': name, 'entry': entry, 'file': src, 'line': 0,
                         'stack_bytes': size, 'max_depth': d, 'headroom': head,
                         'biz_depth': biz if d > size else None,
                         'biz_chain': [funcs_aos[c]['name'] for c in biz_ch if c in funcs_aos],
                         'status': st + (';' + ';'.join(notes) if notes else ''),
                         'chain': [funcs_aos[c]['name'] for c in ch if c in funcs_aos]})

    # ---------- 6. 汇总 Markdown 报告
    def load_json(p):
        with open(p, 'r', encoding='utf-8') as f:
            return json.load(f)

    su = load_json(user_json)
    sa = load_json(aos_json)
    with open(threads_json, encoding='utf-8') as f:
        all_threads = json.load(f)['threads']

    # ---------- 6. 汇总 Markdown 报告（U/K 双栈拆分, 全部线程合并一张表）
    def load_json(p):
        with open(p, 'r', encoding='utf-8') as f:
            return json.load(f)

    su = load_json(user_json)
    sa = load_json(aos_json)

    def norm_u(r):
        """user.elf 行: U 列 = ustack_*, K 列 = kstack_*"""
        return {
            'name': r['name'], 'loc': '%s:%s' % (
                os.path.relpath(r['file'], root) if r.get('file') else '', r.get('line', '')),
            'ub': r.get('ustack_bytes'), 'ud': r.get('ustack_depth'), 'uh': r.get('ustack_headroom'),
            'kb': r.get('kstack_bytes'), 'kd': r.get('kstack_depth'), 'kh': r.get('kstack_headroom'),
            'status': r.get('status', ''), 'chain': r.get('chain', []),
            'biz': r.get('biz_depth'), 'biz_chain': r.get('biz_chain', []),
            'depth_key': (r.get('ustack_depth') or 0),
        }

    def norm_a(r):
        """aos.elf 行(驱动/系统任务): 单栈, 全部记 K 列, U 列留空。
        stack_scan.py(aos) 输出 kstack_* 字段; 编排器自算的系统任务行用 stack_bytes/max_depth 旧名"""
        loc_src = r.get('file', '')
        kb = r.get('kstack_bytes', r.get('stack_bytes'))
        kd = r.get('kstack_depth', r.get('max_depth'))
        kh = r.get('kstack_headroom', r.get('headroom'))
        return {
            'name': r['name'], 'loc': '%s:%s' % (loc_src, r.get('line', '')),
            'ub': None, 'ud': None, 'uh': None,
            'kb': kb, 'kd': kd, 'kh': kh,
            'status': r.get('status', ''), 'chain': r.get('chain', []),
            'biz': r.get('biz_depth'), 'biz_chain': r.get('biz_chain', []),
            'depth_key': (kd or 0),
        }

    all_rows = ([norm_u(r) for r in su['threads']]
                + [norm_a(r) for r in sa['threads']]
                + [norm_a(r) for r in sys_rows])

    md = ['# 栈深静态扫描报告', '',
          '- 应用源码: `%s`' % args.app_src,
          '- 应用镜像: `%s`' % args.elf_user,
          '- 内核镜像: `%s`' % args.elf_aos,
          '- 架构: AK39xx(ARM926EJ-S) + AliOS 双空间。U=应用栈(user.elf 调用图), '
          'K=内核栈: pthread 固定 6144B(深度为 do_syscall 静态近似, 共用路径), '
          '驱动/系统任务单栈全记 K 列。',
          '', '## 全线程栈数据（U/K 拆分）', '',
          '| 线程 | 创建位置 | U栈大小 | U栈深 | U余量 | K栈大小 | K栈深 | K余量 | 状态 |',
          '|---|---|---:|---:|---:|---:|---:|---:|---|']
    def f(v):
        return v if v is not None else '-'

    def fd(v, r, col):
        """栈深单元格: 溢出行在溢出列输出 业务/最深 双值（如 304/3736）。
        col: 'u' 或 'k', 与镜像溢出判定列对应（user.elf→u, aos.elf→k）。
        仅当 业务<最深 时显示双值（环图下业务可能≥最深, 此时单值）。"""
        if v is None:
            return '-'
        ovf_col = 'u' if r['ub'] is not None else 'k'
        if col == ovf_col and r.get('biz') is not None and r['biz'] < v:
            return '%d/%d' % (r['biz'], v)
        return '%d' % v

    for r in sorted(all_rows, key=lambda x: -x['depth_key']):
        md.append('| %s | %s | %s | %s | %s | %s | %s | %s | %s |' % (
            r['name'], r['loc'], f(r['ub']), fd(r['ud'], r, 'u'), f(r['uh']),
            f(r['kb']), fd(r['kd'], r, 'k'), f(r['kh']), r['status'].split(';')[0]))
    md.append('')
    md.append('> 栈深列 `a/b` 格式（如 304/3736, 仅供参考）: a=正常业务路径栈深'
              '（剪掉打印子树后的最深链）, b=静态最深路径（含错误/清理分支里的打印等）。'
              'b>a 表示最深链经过仅在错误分支执行的路径（ulog_printk→vsnprintf 约 2.5~4KB）, '
              '平时不会走到, 但条件真实可达（非法时间/盘拔出/异常清理等）, 栈仍需按 b 预留或加大。')
    md.append('')

    # 统计总览
    total = len(all_rows)
    has = sum(1 for r in all_rows if r['ud'] is not None or r['kd'] is not None)
    ovr = sum(1 for r in all_rows
              if ((r['ud'] is not None and r['ub'] is not None and r['ud'] > r['ub'])
                  or (r['kd'] is not None and r['kb'] is not None and r['kd'] > r['kb'])))
    low = sum(1 for r in all_rows
              if ((r['uh'] is not None and r['ub'] and 0 < r['uh'] < r['ub'] * 0.1)
                  or (r['kh'] is not None and r['kb'] and 0 < r['kh'] < r['kb'] * 0.1)))
    ov_idx = md.index('## 全线程栈数据（U/K 拆分）')

    # 溢出行按成因分三类
    def ovf_col_of(r):
        return 'u' if r['ub'] is not None else 'k'

    def depth_of(r, col):
        return r['ud'] if col == 'u' else r['kd']

    def size_of(r, col):
        return r['ub'] if col == 'u' else r['kb']

    hard, printbr, low_rows = [], [], []
    for r in all_rows:
        col = ovf_col_of(r)
        d, sz = depth_of(r, col), size_of(r, col)
        if d is None or sz is None or d <= sz:
            if ((r['uh'] is not None and r['ub'] and 0 < r['uh'] < r['ub'] * 0.1)
                    or (r['kh'] is not None and r['kb'] and 0 < r['kh'] < r['kb'] * 0.1)):
                low_rows.append(r)
            continue
        biz = r.get('biz')
        if biz is not None and biz < d and biz <= sz:
            printbr.append(r)       # 业务路径不超栈, 超栈的是错误/打印分支
        else:
            hard.append(r)          # 业务路径本身超栈(或未分类/无业务值)

    concl = ['## 总览', '',
             '| 线程总数 | 有栈深数据 | 溢出风险 | 余量不足(<10%) |',
             '|---:|---:|---:|---:|',
             '| %d | %d | %d | %d |' % (total, has, ovr, low),
             '']
    if hard:
        concl.append('### 结论 1: 确定性溢出（业务路径即超栈, 必须处理）')
        concl.append('')
        for r in hard:
            col = ovf_col_of(r)
            d, sz = depth_of(r, col), size_of(r, col)
            # 环图下业务计算值可能不低于全图最深值, 取大者为有效最深
            biz = r.get('biz') or 0
            d_eff = max(d, biz)
            need = ((d_eff * 2 + 4095) // 4096) * 4096
            concl.append('- **%s**（%s栈 %dB, 最深 %dB, 超 %dB%s）: 运行到即溢出。'
                         '建议栈提到 %dB（≥2×最深）, 或将深层局部大数组改堆分配。'
                         % (r['name'], col.upper(), sz, d_eff, d_eff - sz,
                            ', 业务路径已达 %dB' % biz if 0 < biz < d else '',
                            need))
        concl.append('')
    if printbr:
        concl.append('### 结论 2: 错误/打印分支型风险（正常业务不溢出, 错误分支可达溢出）')
        concl.append('')
        concl.append('以下线程静态最深链经过**错误/清理分支**里的打印路径'
                     '（`ulog_printk`/`ak_print`→`vsnprintf`→newlib 格式化, ≈2.5~4KB）。'
                     '正常业务路径只有几百~1KB（表中 a 值）, 与实测水位吻合; '
                     '但错误分支真实可达（非法时间、盘拔出、异常清理等）, 一旦走到即溢出。')
        concl.append('')
        for r in printbr:
            col = ovf_col_of(r)
            d, sz = depth_of(r, col), size_of(r, col)
            # 建议: 2×最深路径向上取 4KB 整, 且不低于现栈的下一个 4KB 整
            need = max(((d * 2 + 4095) // 4096) * 4096,
                       ((sz + 4095) // 4096) * 4096)
            concl.append('- **%s**: 业务路径 %dB / 最深 %dB, 栈仅 %dB → 建议栈提到 %dB 消除隐患'
                         % (r['name'], r['biz'], d, sz, need))
        concl.append('')
    if low_rows:
        concl.append('### 结论 3: 余量不足（<10%, 建议加大）')
        concl.append('')
        for r in low_rows:
            col = ovf_col_of(r)
            concl.append('- **%s**（%s栈 %dB, 最深 %dB, 余量 %dB）'
                         % (r['name'], col.upper(), size_of(r, col), depth_of(r, col),
                            size_of(r, col) - depth_of(r, col)))
        concl.append('')
    concl.append('> 注: 静态深度为下界估计（未解析间接调用未计入）, 与实测峰值比通常 0.7~1.1; '
                 '表格中 `业务/最深` 双值仅供参考。')
    concl.append('')
    md[ov_idx:ov_idx] = concl

    # 风险/最深调用链附录
    md.append('')
    md.append('## 最深调用链（按深度降序, 截断前 10 帧）')
    md.append('')
    for r in sorted(all_rows, key=lambda x: -x['depth_key']):
        if r['chain'] and r['depth_key']:
            md.append('- **%s** (%s栈, 深 %d B): `%s`' % (
                r['name'], 'U' if r['ud'] else 'K', r['depth_key'],
                ' -> '.join(r['chain'][:10])))
            if r.get('biz') is not None and r.get('biz_chain') \
                    and r['biz'] < r['depth_key'] and r['biz_chain'] != r['chain']:
                md.append('  - 业务路径链 (%d B): `%s`' % (
                    r['biz'], ' -> '.join(r['biz_chain'][:10])))
    md.append('')
    if sc_depth:
        md.append('## pthread 内核栈共用路径说明')
        md.append('')
        md.append('- do_syscall 最大业务栈深: **%d B** (6144B 栈剩余裕量 %d B), 所有 pthread 共用' % (sc_depth, 6144 - sc_depth))
        md.append('- 最深链: `%s`' % ' -> '.join(funcs_aos[c]['name'] for c in sc_chain[:12] if c in funcs_aos))
        if meta.get('indirect'):
            md.append('- 注意: 链上含未解析间接调用, 实际可能更深')
        md.append('')

    report = os.path.join(outdir, 'report.md')
    with open(report, 'w', encoding='utf-8') as f:
        f.write('\n'.join(md))
    print('\n==> 报告已生成: %s' % report)
    # 摘要打印
    i = md.index('## 总览')
    print('\n'.join(md[i:i + 10]))

if __name__ == '__main__':
    main()
