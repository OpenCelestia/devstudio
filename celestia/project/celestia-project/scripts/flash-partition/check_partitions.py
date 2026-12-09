#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AK3918AV130 flash 分区一致性校验（flash-partition-resize skill 自带）

用法:
    python3 check_partitions.py <env.cfg> <burntool_config.txt>

以 env cfg 中的 mtdparts 为基准，校验:
  1. 所有分区 offset/size 4K 对齐
  2. 分区连续无缝（后一分区 offset == 前一分区 offset+size）
  3. 总表收于 flash 容量（结束地址为 2 的幂）
  4. root=/dev/mtdblockN 与 ROOTFS 在分区表中的序号一致
  5. burntool txt（UTF-16LE）中 download_to_nandN 的分区名/offset/size 与 mtdparts 逐项一致
     （txt 中 size 与 mtdparts size 相同；首分区若 txt size == 结束地址则按结束地址比对）
  6. download_to_nand count 与实际条目数一致

退出码: 0 通过, 1 存在不一致
"""
import re
import sys

ERASE_BLOCK = 0x1000  # NOR 4K


def parse_size(s):
    s = s.strip()
    m = re.match(r'^(0[xX][0-9a-fA-F]+|\d+)([kKmM]?)$', s)
    if not m:
        raise ValueError('无法解析大小: %r' % s)
    val = int(m.group(1), 0)
    mult = m.group(2).lower()
    if mult == 'k':
        val *= 1024
    elif mult == 'm':
        val *= 1024 * 1024
    return val


def parse_mtdparts(cfg_path):
    """从 env cfg 提取 mtdparts 行 -> [(name, offset, size), ...]"""
    with open(cfg_path, 'r', encoding='utf-8', errors='replace') as f:
        text = f.read()
    m = re.search(r'mtdparts\s*=\s*[\w.-]+:(.*)', text)
    if not m:
        print('ERROR: cfg 中未找到 mtdparts 行: %s' % cfg_path)
        sys.exit(1)
    body = m.group(1).strip()
    parts = []
    for entry in body.split(','):
        em = re.match(r'^(\d+[kKmM]?|0[xX][0-9a-fA-F]+)@0x([0-9a-fA-F]+)\((\w+)\)$', entry.strip())
        if not em:
            print('ERROR: 无法解析分区条目: %r' % entry)
            sys.exit(1)
        parts.append((em.group(3), int(em.group(2), 16), parse_size(em.group(1))))
    return parts, text


def is_pow2(n):
    return n > 0 and (n & (n - 1)) == 0


def check_layout(parts, errors):
    end = 0
    for name, off, size in parts:
        if off % ERASE_BLOCK:
            errors.append('%s offset 0x%X 不是 4K 对齐' % (name, off))
        if size % ERASE_BLOCK:
            errors.append('%s size 0x%X 不是 4K 对齐' % (name, size))
        if off != end:
            errors.append('%s@0x%X 与前一分区结束 0x%X 不衔接' % (name, off, end))
        end = off + size
    if not is_pow2(end):
        errors.append('总表结束地址 0x%X 不是 2 的幂（未收于 flash 容量边界）' % end)
    return end


def check_root_index(parts, cfg_text, warnings):
    names = [p[0] for p in parts]
    if 'ROOTFS' in names:
        idx = names.index('ROOTFS')
        for m in re.finditer(r'root=/dev/mtdblock(\d+)', cfg_text):
            if int(m.group(1)) != idx:
                warnings.append('cfg 中 root=/dev/mtdblock%s 与 ROOTFS 表内序号 %d 不一致'
                                '（历史遗留现象，boot_normal 实际以 env 为准，需人工确认）'
                                % (m.group(1), idx))


def parse_burntool(txt_path):
    with open(txt_path, 'rb') as f:
        raw = f.read()
    try:
        text = raw.decode('utf-16')
    except UnicodeDecodeError:
        text = raw.decode('utf-8', errors='replace')
    entries = {}  # name -> (offset, size)
    count = None
    n = 0
    for m in re.finditer(r'download_to_nand(\d+)\s*=\s*(\S+),\s*(\w+),\s*(0x[0-9a-fA-F]+),\s*(0x[0-9a-fA-F]+)', text):
        n += 1
        entries[m.group(3).upper()] = (int(m.group(4), 16), int(m.group(5), 16))
    cm = re.search(r'download_to_nand\s+count\s*=\s*(\d+)', text)
    if cm:
        count = int(cm.group(1))
    return entries, count, n


def main():
    if len(sys.argv) != 3:
        print(__doc__)
        sys.exit(2)
    cfg_path, txt_path = sys.argv[1], sys.argv[2]
    parts, cfg_text = parse_mtdparts(cfg_path)
    errors = []
    warnings = []
    end = check_layout(parts, errors)
    check_root_index(parts, cfg_text, warnings)

    entries, count, actual = parse_burntool(txt_path)
    if count is not None and count != actual:
        errors.append('txt: download_to_nand count=%d 与实际条目数 %d 不一致' % (count, actual))

    # burntool txt 中 LASTWORD 历史上拼写作 LASTWOR
    alias = {'LASTWORD': 'LASTWOR'}

    # burntool 首个条目 size 有的是分区结束地址而非 size，按两种口径都接受
    first_name = parts[0][0]
    for name, off, size in parts:
        key = entries.get(name) or entries.get(alias.get(name, name))
        if key is None:
            errors.append('txt 中缺少分区 %s 的 download_to_nand 条目' % name)
            continue
        toff, tsize = key
        if toff != off:
            errors.append('txt %s offset 0x%X != mtdparts 0x%X' % (name, toff, off))
        size_ok = (tsize == size) or (name == first_name and tsize == off + size)
        if not size_ok:
            errors.append('txt %s size 0x%X != mtdparts 0x%X' % (name, tsize, size))

    print('分区表 (%s):' % cfg_path)
    for name, off, size in parts:
        print('  %-8s off=0x%06X size=0x%06X (%dK) end=0x%06X'
              % (name, off, size, size // 1024, off + size))
    print('总容量收口: 0x%X (%dMB)' % (end, end // (1024 * 1024)))
    if errors:
        print('\n发现 %d 处不一致:' % len(errors))
        for e in errors:
            print('  ✗ ' + e)
        sys.exit(1)
    if warnings:
        print('\n警告 %d 处:' % len(warnings))
        for w in warnings:
            print('  ⚠ ' + w)
    print('\n✓ 校验通过: 4K对齐 / 连续无缝 / 收口 / root序号 / cfg与txt一致')


if __name__ == '__main__':
    main()
