#!/usr/bin/env python3
"""
AOS 配置项扩散分析：给定一个配置项，回答

  - 它最终取值是什么、从哪来（Kconfig 默认值 / defconfig / autoconf.h /
    头文件兜底 / 构建脚本 -D）——AOS 有六个来源，不是常规 kconfig 的三个
  - 哪些文件在引用它、按什么方式引用（`#if` / `#if ==1` / `defined()`，语义不同）
  - 它在各 defconfig 里取值是否一致
  - 全量体检：哪些配置项被引用却无任何定义（新开关没生效，或拼写错）

AOS 的坑：kconfig 符号**多数不带 CONFIG_ 前缀**（autoconf.h 里 123 个定义
只有 9 个带 CONFIG_），照 linux 习惯 grep CONFIG_XXX 会漏掉九成配置项。

用法：
    python3 config_impact.py CONFIG_REMAP
    python3 config_impact.py ULOG_CONFIG_LOG_SIZE
    python3 config_impact.py --audit                    # 全量体检
    python3 config_impact.py CONFIG_REMAP --json out.json
    python3 config_impact.py CONFIG_REMAP --all-refs    # 不截断引用列表
"""

import argparse
import glob
import json
import os
import re
import sys
from collections import defaultdict

CODE_EXT = ('.c', '.h', '.cpp', '.S', '.s')
MAKE_NAMES = ('Makefile', 'makefile', 'rules.mk')
MAKE_EXT = ('.mk',)
KCONFIG_NAMES = ('Config.in', 'Kconfig')

SKIP_DIRS = {'.git', 'out', '__pycache__', '.repo'}

# 审计默认排除：自带独立配置体系的第三方代码
DEFAULT_SKIP_TREES = (
    # 构建产物
    'workbench/workspace',
    # 自带独立配置体系的第三方代码
    'os/uboot',
    'os/driver/wifi',
    'os/kernel/components/network/lwip',
    'os/kernel/components/fs/littlefs',
    'os/kernel/components/fs/fatfs',
    'apps/test/benchmark',
    'apps/rtsp/src/webrtc/third_party',
    'platform/sandbox/ble_host',
    'platform/sandbox/awtk/awtk-aos/3rd',
    'platform/ext_module/src/mbedtls',
    'platform/ext_module/src/lwip',
    'platform/ext_module/test',
)

NAME_RE = re.compile(r'^(?:CONFIG_)?[A-Z][A-Z0-9_]{2,}$')

AUTOCONF_DEF = re.compile(r'#define\s+((?:CONFIG_)?[A-Z][A-Z0-9_]+)\s*(.*)')
DEFCONFIG_SET = re.compile(r'^\s*((?:CONFIG_)?[A-Z][A-Z0-9_]+)\s*=\s*(.*)$')
DEFCONFIG_UNSET = re.compile(r'^\s*#\s*((?:CONFIG_)?[A-Z][A-Z0-9_]+)\s+is not set')
CMD_DEF = re.compile(r'-D\s*((?:CONFIG_)?[A-Z][A-Z0-9_]+)(?:=([^\s"\'\\]*))?')
MAKE_ASSIGN = re.compile(r'^\s*((?:CONFIG_)?[A-Z][A-Z0-9_]+)\s*[:?]?=\s*(\S+)', re.M)
# AOS 构建系统用 GLOBAL_DEFINES += X 往编译命令里加 -DX（不带 -D 前缀的写法）
GLOBAL_DEFINES = re.compile(r'^\s*GLOBAL_DEFINES\s*\+?=\s*(.+)$', re.M)

KCONFIG_ENTRY = re.compile(r'^\s*(?:menu)?config\s+([A-Za-z_][A-Za-z0-9_]*)\s*$')
KCONFIG_DEFAULT = re.compile(r'^\s*default\s+(.+?)\s*$')

# 只在预处理条件里认配置引用，避免把 NULL 之类普通宏算进来
PP_LINE = re.compile(r'^\s*#\s*(?:if|ifdef|ifndef|elif)\b(.*)$')
PP_IDENT = re.compile(r'\b((?:CONFIG_)?[A-Z][A-Z0-9_]{2,})\b')


def strip_c_comment(line):
    s = line.strip()
    if s.startswith('/*') or s.startswith('*') or s.startswith('//'):
        return ''
    i = s.find('/*')
    if i != -1:
        s = s[:i]
    i = s.find('//')
    if i != -1:
        s = s[:i]
    return s.strip()


def strip_hash_comment(line):
    s = line.strip()
    return '' if s.startswith('#') or s.startswith(';') else s


def iter_files(root, want, skip_trees=()):
    skips = [os.path.join(root, t) for t in skip_trees]
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        if any(dirpath == s or dirpath.startswith(s + os.sep) for s in skips):
            dirnames[:] = []
            continue
        for fn in filenames:
            p = os.path.join(dirpath, fn)
            if want == 'code' and fn.endswith(CODE_EXT):
                yield p
            elif want == 'make' and (fn in MAKE_NAMES or fn.endswith(MAKE_EXT)):
                yield p
            elif want == 'shell' and fn.endswith('.sh'):
                yield p
            elif want == 'defconfig' and 'defconfig' in fn:
                yield p
            elif want == 'kconfig' and fn in KCONFIG_NAMES:
                yield p


def rel(p, root):
    try:
        return os.path.relpath(p, root)
    except ValueError:
        return p


class Sources:
    """配置项的定义来源。AOS 有六个，比常规 kconfig 多三个。"""

    def __init__(self, root, skip_trees=()):
        self.root = root
        self.skip_trees = skip_trees
        self.autoconf = {}      # name -> (value, path)
        self.defconfigs = {}    # name -> {defconfig: value}
        self.kconfigs = {}      # name -> {Config.in: default}
        self.header_defs = {}   # name -> {header: value}
        self.cmdline = {}       # name -> {file: [values]}
        self.makevars = {}      # name -> {file: value}
        self.global_defs = {}   # name -> {file: '1'}  GLOBAL_DEFINES += X
        self._load()

    def _load(self):
        # 1) autoconf.h —— kconfig-conf 产物，最终生效值
        for p in glob.glob(os.path.join(self.root, 'os/kernel/out/config/autoconf.h')):
            for line in open(p, errors='ignore'):
                m = AUTOCONF_DEF.match(strip_c_comment(line))
                if m:
                    self.autoconf[m.group(1)] = (m.group(2).strip() or '1', rel(p, self.root))

        # 2) Kconfig / Config.in —— 默认值来源
        for p in iter_files(self.root, 'kconfig', self.skip_trees):
            self._parse_kconfig(p)

        # 3) 各 defconfig —— 平台声明
        for p in iter_files(self.root, 'defconfig'):
            for line in open(p, errors='ignore'):
                m = DEFCONFIG_SET.match(line)
                if m:
                    self.defconfigs.setdefault(m.group(1), {})[rel(p, self.root)] = m.group(2).strip()
                    continue
                m = DEFCONFIG_UNSET.match(line)
                if m:
                    self.defconfigs.setdefault(m.group(1), {})[rel(p, self.root)] = 'n'

        # 4) 头文件里的 #define 兜底
        for p in iter_files(self.root, 'code', self.skip_trees):
            if not p.endswith('.h'):
                continue
            try:
                lines = open(p, errors='ignore').read().splitlines()
            except OSError:
                continue
            for line in lines:
                m = AUTOCONF_DEF.match(strip_c_comment(line))
                if not m:
                    continue
                name, val = m.group(1), m.group(2).strip()
                # 收集所有头文件 #define，唯一排除 include guard
                # （XXX_H / XXX_H_ / XXX_INCLUDED 结尾，值是空或 1）。
                # 兜底默认值有 #ifndef 守护、直接开关是裸 #define、
                # 带 #else 分支的变体 —— 三种写法都要算"有定义"，
                # 否则会把大量真实定义误报成孤儿。
                if re.search(r'_(?:H|H_|INCLUDED|INCLUDED_)$', name) and val in ('', '1'):
                    continue
                self.header_defs.setdefault(name, {})[rel(p, self.root)] = val or '1'

        # 5) 构建脚本 -D 与 make 变量 —— 绕过 kconfig 的另一条腿
        for kind in ('make', 'shell'):
            for p in iter_files(self.root, kind):
                txt = open(p, errors='ignore').read()
                for line in txt.splitlines():
                    code = strip_hash_comment(line)
                    if not code:
                        continue
                    for m in CMD_DEF.finditer(code):
                        self.cmdline.setdefault(m.group(1), {}).setdefault(
                            rel(p, self.root), []).append(m.group(2) or '1')
                if kind == 'make':
                    for m in MAKE_ASSIGN.finditer(txt):
                        self.makevars.setdefault(m.group(1), {})[rel(p, self.root)] = m.group(2)
                    for m in GLOBAL_DEFINES.finditer(txt):
                        for tok in m.group(1).split():
                            tok = tok.strip('"\'')
                            if NAME_RE.match(tok):
                                self.global_defs.setdefault(tok, {})[
                                    rel(p, self.root)] = '1'

    def _parse_kconfig(self, path):
        cur = None
        for raw in open(path, errors='ignore'):
            line = raw.split('#', 1)[0]
            m = KCONFIG_ENTRY.match(line)
            if m:
                cur = m.group(1)
                self.kconfigs.setdefault(cur, {})[rel(path, self.root)] = None
                continue
            if cur is None:
                continue
            m = KCONFIG_DEFAULT.match(line)
            if m and self.kconfigs[cur].get(rel(path, self.root)) is None:
                self.kconfigs[cur][rel(path, self.root)] = m.group(1)
                continue
            # 遇到新的顶层块（if/endif/choice/menu/source/comment）就结束当前条目
            if re.match(r'^\s*(?:if|endif|choice|endchoice|menu|endmenu|source|comment|config|menuconfig)\b', line):
                cur = None

    def known(self):
        # 只统计像配置项名的（全大写/可带 CONFIG_），挡住 Kconfig 解析里混入的杂项
        def filt(d):
            return {k for k in d if NAME_RE.match(k)}
        return (filt(self.autoconf) | filt(self.defconfigs) | filt(self.kconfigs)
                | filt(self.header_defs) | filt(self.cmdline) | filt(self.makevars)
                | filt(self.global_defs))

    def resolve(self, name):
        """合并各来源，给结论与证据。CONFIG_ 前缀变体一并查。"""
        out = {'name': name, 'sources': {}, 'verdict': None, 'notes': [], 'aliases': []}

        variants = [name]
        if name.startswith('CONFIG_'):
            variants.append(name[len('CONFIG_'):])
        else:
            variants.append('CONFIG_' + name)

        seen = {}
        for v in variants:
            got = self._gather(v)
            if got:
                seen[v] = got

        if not seen:
            out['verdict'] = '★ 无任何定义 —— 引用它等于恒为 0/未定义'
            return out

        main = name if name in seen else next(iter(seen))
        out['aliases'] = [v for v in seen if v != main]
        data = seen[main]

        for k in ('autoconf', 'kconfig', 'defconfig', 'header_define',
                  'cmdline_-D', 'global_defines', 'make_var'):
            if data.get(k):
                out['sources'][k] = data[k]

        defconf = data.get('defconfig') or {}
        if len(set(defconf.values())) > 1:
            out['notes'].append(
                f'各 defconfig 取值不一致：{sorted(set(defconf.values()))} —— 平台间行为不同')

        cmd = data.get('cmdline_-D') or {}
        allv = {v for vs in cmd.values() for v in vs}
        if len(allv) > 1:
            out['notes'].append(f'构建脚本 -D 传了多个值：{sorted(allv)} —— 取决于构建分支')

        hdr = data.get('header_define') or {}
        if len(set(hdr.values())) > 1:
            out['notes'].append('多个头文件以不同值定义 —— 结果取决于包含顺序')

        if 'autoconf' in out['sources']:
            out['verdict'] = 'kconfig 管理（autoconf.h 有最终值）'
        elif 'cmdline_-D' in out['sources']:
            out['verdict'] = '绕过 kconfig，构建脚本 -D 注入'
        elif 'global_defines' in out['sources']:
            out['verdict'] = 'AOS 构建系统 GLOBAL_DEFINES 注入（非 kconfig）'
        elif 'header_define' in out['sources']:
            out['verdict'] = '头文件 #define 兜底，非 kconfig 管理'
        elif 'kconfig' in out['sources']:
            out['verdict'] = 'Kconfig 有默认值，但 autoconf.h 未生成（该配置可能未启用）'
        else:
            out['verdict'] = '仅在某份 defconfig 中声明'
        return out

    def _gather(self, name):
        d = {}
        if name in self.autoconf:
            v, p = self.autoconf[name]
            d['autoconf'] = {'value': v, 'file': p}
        if name in self.defconfigs:
            d['defconfig'] = self.defconfigs[name]
        if name in self.kconfigs:
            d['kconfig'] = {k: (v if v else '(空)') for k, v in self.kconfigs[name].items()}
        if name in self.header_defs:
            d['header_define'] = self.header_defs[name]
        if name in self.cmdline:
            d['cmdline_-D'] = self.cmdline[name]
        if name in self.makevars:
            d['make_var'] = self.makevars[name]
        if name in self.global_defs:
            d['global_defines'] = self.global_defs[name]
        return d


def classify_usage(line):
    s = strip_c_comment(line)
    if not s:
        return 'comment'
    if re.search(r'defined\s*\(', s):
        return 'ifdef-defined'
    if re.search(r'#\s*ifndef\b', s):
        return 'ifndef'
    if re.search(r'#\s*if\s+!', s):
        return 'if-not'
    if re.search(r'==\s*[0-9]', s) or re.search(r'[0-9]\s*==', s):
        return 'if-eq'
    if re.search(r'#\s*if\b', s):
        return 'if-truthy'
    if 'defined(' in s or 'defined (' in s:
        return 'defined()'
    return 'other'


USAGE_RISK = {
    'if-eq': '依赖精确数值；未定义时按 0 处理，#if (X == 1) 静默失效',
    'if-truthy': '依赖非零；-DX=0 为假，但 -DX 不带值时默认为 1',
    'ifdef-defined': '只看是否出现；-DX=0 仍判为真（最常见陷阱）',
    'ifndef': '只在未定义时成立；与 #define X 0 的兜底写法配合时容易误判',
}


def scan_refs(root, names):
    pat = re.compile(r'\b(?:' + '|'.join(re.escape(n) for n in names) + r')\b')
    hits = defaultdict(list)
    for kind in ('code', 'make', 'shell'):
        for p in iter_files(root, kind):
            try:
                lines = open(p, errors='ignore').read().splitlines()
            except OSError:
                continue
            for i, line in enumerate(lines, 1):
                if not pat.search(line):
                    continue
                if kind == 'code':
                    usage = classify_usage(line)
                else:
                    usage = 'comment' if not strip_hash_comment(line).strip() else 'make/shell'
                hits[kind].append({
                    'file': rel(p, root), 'line': i,
                    'text': line.strip()[:150], 'usage': usage,
                })
    return hits


def audit(root, sources, skip_trees):
    referenced = defaultdict(set)
    for p in iter_files(root, 'code', skip_trees):
        try:
            lines = open(p, errors='ignore').read().splitlines()
        except OSError:
            continue
        for line in lines:
            code = strip_c_comment(line)
            if not code:
                continue
            # 只统计预处理条件本身：整行是 #if/#ifdef/#elif，
            # 或该行确实以 defined(...) 形式出现在 #if 里。
            # 普通代码里出现 RHINO_CONFIG_USER_PRI_MAX 这类用法不算「条件引用」，
            # 它们由头文件的默认值提供，不属于孤儿。
            if not PP_LINE.match(code):
                continue
            for m in PP_IDENT.finditer(code):
                name = m.group(1)
                if NAME_RE.match(name):
                    referenced[name].add(rel(p, root))

    known = sources.known()
    known_bare = {n[len('CONFIG_'):] if n.startswith('CONFIG_') else n for n in known}

    # 只审计项目真正管理的命名空间：从已定义的名字里提取「首个下划线前的词」，
    # 出现 >=3 次的才算一个被管理的命名空间。这样砍掉第三方库里
    # SDL_*/INI_*/ARRAY_SIZE 这类与配置无关的条件宏噪音。
    auth = (set(sources.autoconf) | set(sources.defconfigs)
            | set(sources.kconfigs) | set(sources.cmdline)
            | set(sources.makevars) | set(sources.global_defs))
    ns_count = defaultdict(int)
    for n in auth:
        bare = n[len('CONFIG_'):] if n.startswith('CONFIG_') else n
        if '_' in bare:
            ns_count[bare.split('_', 1)[0]] += 1
    managed_ns = {ns for ns, c in ns_count.items() if c >= 3}
    managed_ns.add('CONFIG')   # CONFIG_ 前缀永远算

    orphan = {}
    for name, files in referenced.items():
        bare = name[len('CONFIG_'):] if name.startswith('CONFIG_') else name
        if name in known or bare in known_bare:
            continue
        ns = name.split('_', 1)[0]
        if ns not in managed_ns:
            continue
        orphan[name] = sorted(files)
    return referenced, known, orphan, managed_ns


def render_single(res, refs, all_refs):
    L = [f'配置项 {res["name"]}', '=' * 64, f'结论：{res["verdict"]}']
    if res['aliases']:
        L.append(f'（同名变体同时存在：{", ".join(res["aliases"])}）')

    if res['sources']:
        L.append('')
        L.append('定义来源（AOS 最多六个，逐条列出）：')
        titles = {
            'autoconf': 'autoconf.h 最终值',
            'kconfig': 'Kconfig 默认值',
            'defconfig': '各 defconfig 声明',
            'header_define': '头文件 #define 兜底',
            'cmdline_-D': '构建脚本 -D 注入',
            'global_defines': 'GLOBAL_DEFINES += 注入',
            'make_var': 'make 变量',
        }
        for k in ('autoconf', 'kconfig', 'defconfig', 'header_define',
                  'cmdline_-D', 'global_defines', 'make_var'):
            if k not in res['sources']:
                continue
            val = res['sources'][k]
            L.append(f'  [{titles[k]}]')
            if k == 'autoconf':
                L.append(f'    {val["value"]:>10}  {val["file"]}')
            else:
                for f, v in sorted(val.items()):
                    if isinstance(v, list):
                        v = ','.join(v)
                    L.append(f'    {str(v):>10}  {f}')

    for n in res['notes']:
        L.append(f'  ⚠ {n}')

    real = {k: [h for h in v if h['usage'] != 'comment'] for k, v in refs.items()}
    total = sum(len(v) for v in real.values())
    commented = sum(1 for v in refs.values() for h in v if h['usage'] == 'comment')

    L.append('')
    if total == 0:
        L.append('引用点：0 —— 没有任何代码或构建文件用到它（可能是废弃配置）')
        return L

    L.append(f'引用点：{total} 处' + (f'（另有 {commented} 处仅注释提及）' if commented else ''))
    for kind in ('code', 'make', 'shell'):
        if not real.get(kind):
            continue
        L.append(f'  [{kind}] {len(real[kind])} 处')
        by_usage = defaultdict(list)
        for h in real[kind]:
            by_usage[h['usage']].append(h)
        for usage, hs in sorted(by_usage.items(), key=lambda kv: -len(kv[1])):
            risk = USAGE_RISK.get(usage)
            L.append(f'    {usage:14s} {len(hs):3d} 处' + (f'   ← {risk}' if risk else ''))
            shown = hs if all_refs else hs[:5]
            for h in shown:
                L.append(f'      {h["file"]}:{h["line"]}')
                L.append(f'        {h["text"]}')
            if len(hs) > len(shown):
                L.append(f'      … 另有 {len(hs) - len(shown)} 处（--all-refs 展开）')
    return L


def render_audit(referenced, known, orphan, skip_trees, max_show, managed_ns):
    L = [f'预处理条件里引用的宏 {len(referenced)} 个，任一来源有定义 {len(known)} 个']
    if skip_trees:
        L.append(f'已跳过 {len(skip_trees)} 个第三方/产物目录')
    L.append(f'项目管理的命名空间 {len(managed_ns)} 个：'
             + ', '.join(sorted(managed_ns)[:14]) + ('…' if len(managed_ns) > 14 else ''))
    L.append(f'其中引用但无定义：{len(orphan)} 个')
    L.append('')
    if not orphan:
        L.append('没有孤儿引用。')
        return L
    L.append('这些项在 #if/#ifdef/defined() 里被引用，但六个来源都没有定义。')
    L.append('预处理器按 0/未定义处理。若是新加的功能开关，说明它根本没生效。')
    L.append('（第三方库里的同名宏已按命名空间过滤掉）')
    L.append('')
    L.append(f'{"配置项":<44}{"引用":>5}  首个引用位置')
    for name, files in sorted(orphan.items(), key=lambda kv: -len(kv[1]))[:max_show]:
        L.append(f'{name:<44}{len(files):>5}  {files[0]}')
    if len(orphan) > max_show:
        L.append(f'… 另有 {len(orphan) - max_show} 个（调大 --max-show）')
    return L


def main() -> int:
    ap = argparse.ArgumentParser(description='AOS 配置项扩散分析')
    ap.add_argument('config', nargs='?', help='配置项名，如 CONFIG_REMAP 或 ULOG_CONFIG_LOG_SIZE')
    ap.add_argument('--root', default='.', help='工程顶层（默认当前目录）')
    ap.add_argument('--audit', action='store_true', help='全量体检：列出所有孤儿引用')
    ap.add_argument('--json', help='输出 JSON')
    ap.add_argument('--all-refs', action='store_true', help='不截断引用列表')
    ap.add_argument('--max-show', type=int, default=40, help='体检最多列多少项（默认 40）')
    ap.add_argument('--include-thirdparty', action='store_true',
                    help='体检时也扫 os/uboot 等自带配置体系的第三方树')
    args = ap.parse_args()

    root = os.path.abspath(args.root)
    if not os.path.isdir(root):
        print(f'目录不存在: {root}', file=sys.stderr)
        return 2
    if not os.path.isdir(os.path.join(root, 'os')):
        print(f'警告：{root} 下没有 os/ 目录，可能不是 AOS 工程顶层', file=sys.stderr)

    skip = () if args.include_thirdparty else DEFAULT_SKIP_TREES
    sources = Sources(root, skip)

    if args.audit or not args.config:
        referenced, known, orphan, managed_ns = audit(root, sources, skip)
        print("\n".join(render_audit(referenced, known, orphan, skip, args.max_show, managed_ns)))
        if args.json:
            with open(args.json, 'w', encoding='utf-8') as f:
                json.dump({'referenced': len(referenced), 'defined': len(known),
                           'orphans': orphan}, f, ensure_ascii=False, indent=2)
            print(f'\n已写入 {args.json}')
        return 0

    name = args.config
    res = sources.resolve(name)
    refs = scan_refs(root, [name] + res['aliases'])
    print('\n'.join(render_single(res, refs, args.all_refs)))

    if args.json:
        with open(args.json, 'w', encoding='utf-8') as f:
            json.dump({'config': name, 'resolution': res, 'references': refs},
                      f, ensure_ascii=False, indent=2)
        print(f'\n已写入 {args.json}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
