#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""板级 DTS 的 GPIO / pinctrl 配置检查（纯 DTS 分析，不涉及驱动代码）。

回答四个问题，全部只看 DTS 本身：
  1. 每组引脚配成了什么复用功能，还有哪些可选功能（候选功能表）；
  2. 每根 GPIO 的方向、上下拉、驱动强度、输出电平；
  3. 哪些引脚组被节点通过 pinctrl-N 引用了、被哪个节点引用、该节点是否启用；
  4. 有没有 GPIO 冲突（同一根脚被两个启用节点配成不同功能）。

用法:
  check_dts_gpio.py --dts <dts 文件名或路径> [--project <项目根>]
  check_dts_gpio.py --project <项目根> --list-dts

只做只读分析，不修改任何文件。不读驱动源码。
"""

import argparse
import glob
import os
import re
import sys

# ---------------------------------------------------------------- anyka,pull 位域
# 依据板级 dts 中 &gpio 节点上方的注释：
PULL_DOWN_SEL = 1 << 0        # 0=上拉 1=下拉
PULL_EN = 1 << 4              # 上下拉使能
DRIVE_STRENGTH_SHIFT = 8      # bit[9:8] 驱动强度
DIR_INPUT = 1 << 12           # 0=输出 1=输入
DIR_EN = 1 << 15              # 方向使能
INPUT_EN = 1 << 16            # 输入使能
OUT_LEVEL_HIGH = 1 << 20      # 输出电平 0=低 1=高
OUT_LEVEL_EN = 1 << 23        # 输出电平使能
SLEW_EN = 1 << 24             # slew rate 使能

INVALID_PIN = 0xFFFF          # dts 里约定的"该 GPIO 无效"


def decode_pull(val):
    """把 anyka,pull 值解成结构化字段。"""
    if val is None:
        return {"raw": None, "pull": "未配置", "drive": None, "dir": None,
                "input_en": False, "level": None, "slew": False}
    d = {"raw": val, "drive": (val >> DRIVE_STRENGTH_SHIFT) & 0x3,
         "input_en": bool(val & INPUT_EN), "slew": bool(val & SLEW_EN),
         "dir": None, "pull": "无上下拉", "level": None}
    if val & PULL_EN:
        d["pull"] = "下拉" if val & PULL_DOWN_SEL else "上拉"
    if val & DIR_EN:
        d["dir"] = "输入" if val & DIR_INPUT else "输出"
    elif val & INPUT_EN:
        d["dir"] = "输入"
    elif val & OUT_LEVEL_EN:
        d["dir"] = "输出"
    if val & OUT_LEVEL_EN:
        d["level"] = "高" if val & OUT_LEVEL_HIGH else "低"
    return d


def format_pull(d):
    """把 decode_pull 的结果拼成一行说明。"""
    if d["raw"] is None:
        return "未配置 anyka,pull"
    parts = [d["pull"]]
    if d["dir"]:
        parts.append("方向=%s" % d["dir"])
    parts.append("驱动强度=%d" % d["drive"])
    if d["input_en"]:
        parts.append("输入使能")
    if d["level"] is not None:
        parts.append("输出电平=%s" % d["level"])
    if d["slew"]:
        parts.append("slew使能")
    return " / ".join(parts)


# ---------------------------------------------------------------- pinctrl 宏表
def parse_pinctrl_header(path):
    """解析 <chip>_pinctrl.h。

    返回 (pin_num, pin_funcs, func_macro, mipi_pins)：
      pin_num  : {'XGPIO_006': 6}
      pin_funcs: {6: {'CSI_SCLK0': 1, 'GPIO6': 0}}   每个引脚的全部可选功能（按功能号去重）
      func_macro: {'XGPIO_006_FUNC_CSI_SCLK0': (6, 'CSI_SCLK0', 1)}
      mipi_pins: {'L0P': 10, 'L0N': 11, 'L1P': 12, ...}  MIPI 差分对引脚

    宏表里同一个功能号常有多条别名（GPIO000 / GPIO0 都是 0），这里按功能号只留一条，
    优先保留不带前导零的写法。

    MIPI 引脚各芯片不同（AK2659 是 GPIO10/11，AK3918AV130 是 GPIO99/100），
    所以一律从头文件的"MIPI_RX_LnP / LnN"宏里现查，不做任何硬编码。
    """
    pin_num, func_macro = {}, {}
    mipi_pins = {}
    dvp_pins = {}
    mipi_pin_anomalies = {}      # {'L5N': (宏名声明, #define 值)} 头文件里的笔误
    raw_funcs = {}       # pin -> {num: name}
    if not path or not os.path.isfile(path):
        return pin_num, {}, func_macro, mipi_pins, mipi_pin_anomalies, dvp_pins
    with open(path, "r", errors="replace") as f:
        for line in f:
            m = re.match(r"\s*#define\s+XGPIO_(\d+)\s+(\d+)\s*$", line)
            if m:
                pin = int(m.group(2))
                pin_num["XGPIO_" + m.group(1)] = pin
                raw_funcs.setdefault(pin, {}).setdefault(0, "GPIO%d" % pin)
                continue
            m = re.match(r"\s*#define\s+(XGPIO_(\d+)_FUNC_(\w+))\s+(\d+)", line)
            if m:
                pin, name, num = int(m.group(2)), m.group(3), int(m.group(4))
                func_macro[m.group(1)] = (pin, name, num)
                raw_funcs.setdefault(pin, {})[num] = name
                # MIPI_RX_LnP / MIPI_RX_LnN —— 差分对引脚。
                # 宏名前缀偶尔有笔误（真实头文件里出现过 XGPIO_0735_FUNC_MIPI_RX_L5N，
                # 而实际引脚是 XGPIO_075）。宏名数字与 #define 值不一致时，
                # 取两者中较小的那个——更可能是正确引脚号，同时记进 mipi_pin_anomalies。
                # DVP 并行口的引脚命名各芯片不同：
                #   有的头文件叫 DVP_PCLK / DVP_HSYNC / DVP_VSYNC / DVP_D0~D11，
                #   AK3918AV130 这类叫 CSI_CLK / CSI_HSYNC / CSI_VSYNC / CSI_D0~D11。
                # 两种都认，CLK 归一成 PCLK。
                dm = re.fullmatch(r"(?:DVP|CSI)_(PCLK|CLK|HSYNC|VSYNC|D\d+)", name)
                if dm:
                    role = "PCLK" if dm.group(1) == "CLK" else dm.group(1)
                    hn = re.match(r"(XGPIO_\d+)_FUNC_", m.group(1))
                    real = pin_num.get(hn.group(1)) if hn else pin
                    dvp_pins[role] = real if real is not None else pin

                mm = re.fullmatch(r"MIPI_RX_L(\d)([PN])", name)
                if mm:
                    key = "L%s%s" % (mm.group(1), mm.group(2))
                    # 宏名前缀（XGPIO_0735）本身不一定对应真实引脚。
                    # 真实的引脚号定义是 `#define XGPIO_NNN <值>`，
                    # 所以按"前缀字符串"去 pin_num 表里查，而不是按数字重新拼名字。
                    hn = re.match(r"(XGPIO_\d+)_FUNC_", m.group(1))
                    macro_pin = pin_num.get(hn.group(1)) if hn else None
                    if macro_pin is not None:
                        mipi_pins[key] = macro_pin
                    else:
                        # 前缀查不到（头文件宏名笔误，如 XGPIO_0735 而实际是 XGPIO_075）。
                        #
                        # 不要靠"取末尾几位数字"去猜：XGPIO_0735 的末尾两位 35 在表里
                        # 真实存在（GPIO35，SDIO0_DATA0），会得到完全错误的引脚。
                        # 更可靠的依据是差分对的成对关系——Anyka 各芯片上 N 通道恒为
                        # P 通道 + 1（AK2659 10/11；AV130 99/100、78/79、72/73、74/75）。
                        # 所以只要 LnP 已解析出来，就按 LnP+1 推定，并核对引脚确实存在。
                        digits = hn.group(1)[len("XGPIO_"):] if hn else ""
                        declared = int(digits) if digits.isdigit() else pin
                        found = None
                        basis = "无法推定"
                        if key.endswith("N"):
                            p_pin = mipi_pins.get(key[:-1] + "P")
                            if (p_pin is not None
                                    and (p_pin + 1) in set(pin_num.values())):
                                found = p_pin + 1
                                basis = "LnP+1"
                        mipi_pin_anomalies[key] = (declared, found, basis)
                        mipi_pins[key] = found

    pin_funcs = {}
    for pin, bynum in raw_funcs.items():
        # 同一功能号有多条名字时，选"更规范"的：先去掉带前导零的变体
        chosen = {}
        for num, name in bynum.items():
            cur = chosen.get(num)
            if cur is None:
                chosen[num] = name
            elif cur.startswith("GPIO0") and len(cur) > len(name):
                chosen[num] = name       # 用更短的（GPIO0 优于 GPIO000）
        pin_funcs[pin] = {name: num for num, name in chosen.items()}
    return pin_num, pin_funcs, func_macro, mipi_pins, mipi_pin_anomalies, dvp_pins


# ---------------------------------------------------------------- DTS 解析
def strip_comments(text):
    """去掉 C 注释（保留换行以维持行号）。"""
    out, i, n = [], 0, len(text)
    while i < n:
        c = text[i]
        if c == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            out.append(text[i:j + 1])
            i = j + 1
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            j = n if j < 0 else j + 2
            out.append("\n" * text.count("\n", i, j))
            i = j
        elif text.startswith("//", i):
            # 注释到行尾为止；不额外补 \n——原行的换行符会在下一轮被当作普通字符保留，
            # 多补一个会让后续所有行号累积偏移。
            j = text.find("\n", i)
            i = n if j < 0 else j
        else:
            out.append(c)
            i += 1
    return "".join(out)


# 三种节点写法都要能识别，否则子节点挖不干净、属性会串到父节点：
#   &label { ... }          引用并覆盖已有节点
#   label: name { ... }     带标签的节点
#   name { ... }            普通子节点（如 ports { endpoint { ... } }）
NODE_RE = re.compile(
    r"(?:(?P<ref>&)[A-Za-z_][\w-]*\s*\{)"
    r"|(?:(?P<label>[A-Za-z_][\w-]*)\s*:\s*)(?P<name>[A-Za-z_][\w@.,-]*)\s*\{"
    r"|(?P<bare>[A-Za-z_][\w@.,-]*)\s*\{")
PROP_RE = re.compile(r"(?P<name>[A-Za-z_][\w,.-]*)\s*=\s*(?P<val>.*?);", re.S)


def parse_nodes(text, file_path=None, line_offset=0):
    """把 dts 文本拆成节点。属性只取本层（挖掉嵌套子节点）。"""
    nodes = []
    i, n = 0, len(text)
    while i < n:
        m = NODE_RE.search(text, i)
        if not m:
            break
        brace = text.find("{", m.end() - 1)
        if m.group("ref"):
            label = re.match(r"&([A-Za-z_][\w-]*)", m.group(0)).group(1)
            name = label + "@override"
        elif m.group("bare"):
            label, name = None, m.group("bare")     # 无名子节点
        else:
            label, name = m.group("label"), m.group("name")
        depth, j = 1, brace + 1
        while j < n and depth:
            if text[j] == "{":
                depth += 1
            elif text[j] == "}":
                depth -= 1
            j += 1
        body = text[brace + 1:j - 1]

        # 属性只取本层
        flat, k = [], 0
        while k < len(body):
            sub = NODE_RE.search(body, k)
            if not sub:
                flat.append(body[k:])
                break
            flat.append(body[k:sub.start()])
            sb = body.find("{", sub.end() - 1)
            d, jj = 1, sb + 1
            while jj < len(body) and d:
                if body[jj] == "{":
                    d += 1
                elif body[jj] == "}":
                    d -= 1
                jj += 1
            k = jj
        props, prop_lines = {}, {}
        flat_txt = "".join(flat)
        for pm in PROP_RE.finditer(flat_txt):
            name = pm.group("name")
            props[name] = tokenize_value(pm.group("val"))
            # 该属性在**源文件**里的真实行号：body 在原文中从 brace+1 开始，
            # 所以属性在 body 内的偏移加上 brace+1 才是全文偏移。
            am = re.search(r"(?m)^[ \t]*" + re.escape(name) + r"\s*=\s*[<\"0-9]", body)
            if am:
                prop_lines[name] = (text.count("\n", 0, brace + 1 + am.start())
                                    + 1 + line_offset)
            else:
                prop_lines[name] = text.count("\n", 0, m.start()) + 1 + line_offset
        nodes.append({"label": label, "name": name, "props": props,
                      "prop_lines": prop_lines,
                      "line": text.count("\n", 0, m.start()) + 1 + line_offset,
                      "file": file_path})
        i = m.end()
    return nodes


def tokenize_value(raw):
    """属性值 -> token 列表。字符串保留，<...> 内容按空白拆。"""
    raw = raw.strip()
    if '"' in raw:
        strs = re.findall(r'"([^"]*)"', raw)
        rest = re.sub(r'"[^"]*"', " ", raw)
        rest = rest.replace("<", " ").replace(">", " ").replace("&", " ")
        return [t for t in rest.split()] + strs
    return raw.replace("<", " ").replace(">", " ").replace("&", " ").split()


def expand_includes(path, root_dir, seen=None):
    """展开 #include "x.dtsi"，返回 [(文本, 源文件, 行号偏移)]。

    每个片段形如 (该段的原始文本, 它来自哪个文件, 该段第一行在源文件中的行号-1)。
    这样 parse_nodes 算出的行号能直接指回**源文件里的真实行号**。
    """
    seen = seen or set()
    path = os.path.abspath(path)
    if path in seen or not os.path.isfile(path):
        return []
    seen.add(path)
    out = []
    buf, buf_start = [], 1
    with open(path, "r", errors="replace") as f:
        for lineno, line in enumerate(f, 1):
            m = re.match(r'\s*#include\s+"([^"]+)"', line)
            if m:
                if buf:
                    out.append(("".join(buf), path, buf_start - 1))
                out.extend(expand_includes(os.path.join(os.path.dirname(path), m.group(1)),
                                           root_dir, seen))
                buf, buf_start = [], lineno + 1
            else:
                if not buf:
                    buf_start = lineno
                buf.append(line)
    if buf:
        out.append(("".join(buf), path, buf_start - 1))
    return out


def load_dts(path):
    """加载 dts 及其 include，返回 (nodes, pin_num, pin_funcs, header_path)。"""
    dts_dir = os.path.dirname(os.path.abspath(path))
    chip = os.path.basename(os.path.dirname(dts_dir))
    header = None
    for cand in (os.path.join(dts_dir, "include", chip + "_pinctrl.h"),
                 os.path.join(dts_dir, "include", chip.replace("-", "_") + "_pinctrl.h")):
        if os.path.isfile(cand):
            header = cand
            break
    if not header:
        hs = sorted(glob.glob(os.path.join(dts_dir, "include", "*pinctrl*.h")))
        header = hs[0] if hs else None
    pin_num, pin_funcs, func_macro, mipi_pins, mipi_anomalies, dvp_pins = parse_pinctrl_header(header)

    nodes, raw_texts = [], {}
    for text, src, offset in expand_includes(path, dts_dir):
        nodes.extend(parse_nodes(strip_comments(text), src, offset))
        # 保留未去注释的原文，MIPI 分析要从注释里读符号名
        try:
            with open(src, "r", errors="replace") as f:
                raw_texts[src] = f.read()
        except OSError:
            pass
    return (nodes, pin_num, pin_funcs, func_macro, header, raw_texts,
            mipi_pins, mipi_anomalies, dvp_pins)


# ---------------------------------------------------------------- 分析
def resolve_tokens(toks, pin_num, func_macro=None):
    """把 XGPIO_NNN 换成 ('pin', N)；XGPIO_NNN_FUNC_XXX 换成 ('func', N, 'XXX')。"""
    out = []
    for t in toks:
        if t in pin_num:
            out.append(("pin", pin_num[t]))
        elif func_macro and t in func_macro:
            pin, name, num = func_macro[t]
            out.append(("func", num, name))
        else:
            out.append(("raw", t))
    return out


def int_of(tok):
    """token -> int，失败返回 None。"""
    if tok[0] in ("pin", "func"):
        return tok[1]
    try:
        return int(tok[1], 0)
    except (ValueError, TypeError):
        return None


def func_name_of(tok):
    """token -> 功能名（仅 'func' 型 token 有）。"""
    return tok[2] if tok[0] == "func" else None


def collect_groups(nodes, pin_num, pin_funcs, func_macro):
    """收集所有含 anyka,pins 的引脚组，解出每根脚的功能与属性。

    关键语义：
      - anyka,function 可以逐引脚给，也可以只给 1 个值（整组共用同一功能号）；
      - anyka,pull 同理。
    """
    groups = []
    for node in nodes:
        pins_tok = node["props"].get("anyka,pins")
        if not pins_tok:
            continue
        pin_list = [int_of(t) for t in resolve_tokens(pins_tok, pin_num)]
        pin_list = [p for p in pin_list if p is not None]

        func_tok = resolve_tokens(node["props"].get("anyka,function", []), pin_num, func_macro)
        pull_tok = resolve_tokens(node["props"].get("anyka,pull", []), pin_num)

        shared_func = int_of(func_tok[0]) if len(func_tok) == 1 else None
        shared_func_name = func_name_of(func_tok[0]) if len(func_tok) == 1 else None
        shared_pull = int_of(pull_tok[0]) if len(pull_tok) == 1 else None

        entries = []
        for idx, pin in enumerate(pin_list):
            if shared_func is not None:
                func_num, func_name = shared_func, shared_func_name
            elif idx < len(func_tok):
                func_num, func_name = int_of(func_tok[idx]), func_name_of(func_tok[idx])
            else:
                func_num, func_name = None, None

            if shared_pull is not None:
                pull = shared_pull
            elif idx < len(pull_tok):
                pull = int_of(pull_tok[idx])
            else:
                pull = None

            # 宏名缺失时，按功能号在"本引脚的可选功能表"里反查
            avail = pin_funcs.get(pin, {})
            if func_name is None and func_num is not None:
                for k, v in avail.items():
                    if v == func_num:
                        func_name = k
                        break
            if func_name is None and func_num is not None:
                func_name = "func#%d" % func_num

            entries.append({"pin": pin, "func_num": func_num, "func_name": func_name,
                            "pull": decode_pull(pull),
                            "available_funcs": avail})
        groups.append({"label": node["label"], "name": node["name"],
                       "line": node["line"], "file": node["file"],
                       "entries": entries})
    return groups


def find_refs(nodes):
    """找 pinctrl-N = <&group> 的引用。返回 {组名: [(节点名, 启用否, 行号, 文件)]}。"""
    # 先合并同名节点（&label 覆盖）
    merged = {}
    for n in nodes:
        key = n["label"] or n["name"]
        cur = merged.get(key)
        if cur is None:
            merged[key] = {"label": n["label"], "name": n["name"],
                           "props": dict(n["props"]), "line": n["line"], "file": n["file"]}
        else:
            cur["props"].update(n["props"])

    refs = {}
    for key, node in merged.items():
        # 一个节点可以有多个 pinctrl-N（驱动按 sensor/模式挑一个），
        # 这些组是"备选"关系，不会同时生效——冲突判定要用到这个信息。
        alt_props = [p for p in node["props"]
                     if p.startswith("pinctrl-") and p != "pinctrl-names"]
        for prop, toks in node["props"].items():
            if not prop.startswith("pinctrl-") or prop == "pinctrl-names":
                continue
            for t in toks:
                if t in ("default", "idle") or t.startswith("pinctrl"):
                    continue
                refs.setdefault(t, []).append({
                    "node": key, "enabled": node_is_enabled(node),
                    "line": node["line"], "file": node["file"], "prop": prop,
                    "alts": len(alt_props)})
    return refs, merged


def node_is_enabled(node):
    st = node["props"].get("status") if node else None
    if not st:
        return True
    return str(st[0]).strip('"').lower() in ("okay", "ok")


def find_conflicts(groups, refs):
    """同一根 GPIO 被两个「已启用」节点配成不同功能 = 冲突。

    其中一方所在的节点若有多组 pinctrl-N（备选组），该组只在驱动选中它时生效，
    记为 conditional —— 仍然报出，但与"两个 default 组硬抢"分开列。
    """
    owner = {}
    conflicts = []
    for g in groups:
        users = [r for r in refs.get(g["label"], []) if r["enabled"]]
        if not users:
            continue
        who = ",".join(sorted({r["node"] for r in users}))
        alts = max(r.get("alts", 1) for r in users)
        prop = "+".join(sorted({r.get("prop", "?") for r in users}))
        for e in g["entries"]:
            if e["pin"] == INVALID_PIN:
                continue
            cur = owner.get(e["pin"])
            if cur is None:
                owner[e["pin"]] = (who, g["label"], e["func_name"], alts, prop)
            elif cur[0] != who and cur[2] != e["func_name"]:
                conflicts.append({
                    "pin": e["pin"],
                    "a": cur[:3],
                    "b": (who, g["label"], e["func_name"]),
                    "alts_a": cur[3], "prop_a": cur[4],
                    "alts_b": alts, "prop_b": prop,
                    "conditional": cur[3] > 1 or alts > 1,
                })
    return conflicts, owner


# ---------------------------------------------------------------- MIPI lane 配置
# dts 语义（依据驱动 os/driver/ak_camera/av130/ak_mipi_controller.c）：
#
#   for (i = 0; i < 6; i++) {
#       n = (mipi_lane_swap >> (i*4)) & 0xf;
#       mipi_dphy_rx_lane_swap(n, i);       // n = dts 值, i = 逻辑 lane 号
#   }
#
#   mipi_dphy_rx_lane_swap(lane_fun, lane_index):
#       switch (lane_fun) {
#         case SENSOR_D0: value |= (lane_index << 1);  break;   // bit[1:3]
#         case SENSOR_D1: value |= (lane_index << 4);  break;   // bit[4:6]
#         case SENSOR_D2: value |= (lane_index << 7);  break;   // bit[7:9]
#         case SENSOR_D3: value |= (lane_index << 10); break;   // bit[10:12]
#         case SENSOR_C0: value |= (lane_index << 13); break;   // bit[13:15]
#         case SENSOR_C1: value |= (lane_index << 16); break;   // bit[16:18]
#       }
#
# 所以 dts 里第 i 个值的含义是：
#   「逻辑 lane i 的信号，来自芯片 D-PHY 的 SENSOR_<值> 通道」
# D 是数据通道、C 是时钟通道。0xF = MIPI_AS_GPIO，该逻辑 lane 不用作 MIPI。
MIPI_LANE_NAMES = ["L0", "L1", "L2", "L3", "L4", "L5"]
MIPI_LANE_UNUSED = 0xF
# D-PHY 通道名，索引即 dts 里填的数值
MIPI_DPHY_CHANNELS = ["D0", "D1", "D2", "D3", "C0", "C1"]


def extract_comment_symbols(text, prop_line):
    """从属性上方的注释块里提取符号定义与"每 lane 该填什么"的样例。

    板级 dts 的写法（注释里给出符号名，帮助读懂数字）：

        /*
        #define SENSOR_C1    5
        #define SENSOR_C0    4
        ...
        SENSOR_D0    //L0
        SENSOR_C0    //L1
        ...
        */
        csi_mipi_lane_swap = <0x1 0x0 0x4 0x3 0x2 0x5>;

    返回 (symbols, sample)：
      symbols: {'SENSOR_D0': 0, 'SENSOR_C0': 4, ...}   数值 -> 符号名
      sample : ['SENSOR_D0', 'SENSOR_C0', ...]          按 L0~L5 顺序的推荐写法
    """
    lines = text.splitlines()
    if prop_line is None or prop_line > len(lines):
        return {}, []
    # 从属性行往上找**最近紧邻**的注释块。
    # dts 里两个 MIPI 属性各带一个注释块，只有紧贴属性上方的那个才属于它；
    # 找更远的会把另一个属性的符号表也读进来。
    # 允许中间空一两行（有些 dts 属性前面有空行）。
    idx = prop_line - 2          # 0-based，属性上一行
    blank = 0
    while idx >= 0 and not lines[idx].strip():
        idx -= 1
        blank += 1
        if blank > 2:
            return {}, []
    if idx < 0 or not lines[idx].strip().endswith("*/"):
        return {}, []
    end = idx + 1                # 注释块结束的下一行（0-based 排他）
    start = idx
    while start >= 0 and "/*" not in lines[start]:
        start -= 1
    if start < 0:
        return {}, []
    block = lines[start:end]

    symbols, sample = {}, []
    for ln in block:
        m = re.match(r"\s*#define\s+(\w+)\s+(-?\d+|0x[0-9A-Fa-f]+)", ln)
        if m:
            try:
                symbols[int(m.group(2), 0)] = m.group(1)
            except ValueError:
                pass
            continue
        m = re.match(r"\s*(\w+)\s*//\s*L(\d)", ln)
        if m:
            sample.append((int(m.group(2)), m.group(1)))
    sample.sort()
    # MIPI_AS_GPIO 是约定俗成的名字，不一定出现在 #define 里
    symbols.setdefault(MIPI_LANE_UNUSED, "MIPI_AS_GPIO")
    return symbols, [s[1] for s in sample]


def parse_mipi_swap(nodes, texts=None, mipi_pins=None):
    """找出所有定义 csi_mipi_lane_swap 的节点，解成 lane 表。

    texts: {文件名: 文本}，用于回读属性上方的注释（里面写明了符号名）。
    """
    out = []
    for node in nodes:
        lane_tok = node["props"].get("csi_mipi_lane_swap")
        if not lane_tok:
            continue
        # 回读注释：属性名在同一行附近，按属性行号去源码里找
        symbols, sample = {}, []
        pl = (node.get("prop_lines") or {}).get("csi_mipi_lane_swap")
        if texts and pl:
            raw = texts.get(node.get("file"))
            if raw:
                symbols, sample = extract_comment_symbols(raw, pl)
        dndp_tok = node["props"].get("csi_mipi_dndp_swap", [])
        lanes = []
        for i, t in enumerate(lane_tok):
            try:
                v = int(t, 0)
            except (ValueError, TypeError):
                v = None
            dndp = None
            if i < len(dndp_tok):
                try:
                    dndp = int(dndp_tok[i], 0)
                except (ValueError, TypeError):
                    dndp = None
            if v is None:
                state, channel = "无法解析", None
            elif v in (MIPI_LANE_UNUSED, -1, 0xFFFFFFFF):
                state, channel = "不用作 MIPI", None
            elif 0 <= v < len(MIPI_DPHY_CHANNELS):
                state, channel = "使用", MIPI_DPHY_CHANNELS[v]
            else:
                state, channel = "越界(非法值)", None
            # 符号名按当前值反查 #define 表（0 -> SENSOR_D0, 5 -> SENSOR_C1）。
            sym = symbols.get(v) if v is not None else None
            # 引脚按**逻辑 lane 号**查：dts 第 i 项决定 L(i) 用哪组差分对引脚。
            lp = (mipi_pins or {}).get("L%dP" % i)
            ln = (mipi_pins or {}).get("L%dN" % i)
            lanes.append({"index": i, "name": MIPI_LANE_NAMES[i] if i < 6 else "L%d" % i,
                          "raw": v, "raw_text": t, "channel": channel, "state": state,
                          "symbol": sym, "pin_p": lp, "pin_n": ln,
                          "dndp_raw": dndp,
                          "dndp": ("交换 D/N" if dndp else "不交换") if dndp is not None else None})
        out.append({"label": node["label"] or node["name"], "line": node["line"],
                    "file": node["file"], "lanes": lanes, "symbols": symbols,
                    "sample": sample,
                    "has_dndp": bool(dndp_tok), "count": len(lanes)})
    return out


def analyze_mipi(swap_infos):
    """对每个 MIPI 配置做一致性检查，返回问题列表。"""
    problems = []
    for info in swap_infos:
        used = [l for l in info["lanes"] if l["channel"] is not None]
        # 1. 越界
        for l in info["lanes"]:
            if l["state"].startswith("越界"):
                problems.append((info, "lane %s 的值 %s 越界：只能填 0~5 或 0xF(不用作 MIPI)"
                                 % (l["name"], l["raw"])))
        # 2. 同一 D-PHY 通道被多个逻辑 lane 抢 —— 一根通道不可能同时送两路数据
        seen = {}
        for l in used:
            seen.setdefault(l["channel"], []).append(l["name"])
        for ch, names in sorted(seen.items()):
            if len(names) > 1:
                problems.append((info, "D-PHY 通道 %s 被多个逻辑 lane 同时占用：%s"
                                 % (ch, "、".join(names))))
        # 3. lane 数量异常
        if info["count"] not in (0, 6):
            problems.append((info, "lane 数组长度是 %d，期望 6 个（MIPI_RX_L0~5）" % info["count"]))
        # 4. dndp 数组长度与 lane 不一致
        if info["has_dndp"]:
            dndp_len = sum(1 for l in info["lanes"] if l["dndp_raw"] is not None)
            if dndp_len and dndp_len != info["count"]:
                problems.append((info, "csi_mipi_dndp_swap 有 %d 个值，与 lane_swap 的 %d 个不一致"
                                 % (dndp_len, info["count"])))
    return problems


def _anomaly_msg(key, anomaly):
    """把 MIPI 差分对宏名笔误渲染成一行提示。

    anomaly = (declared_digits, resolved_pin, basis)；resolved_pin 可能为 None。
    """
    declared, actual = anomaly[0], anomaly[1]
    basis = anomaly[2] if len(anomaly) > 2 else ""
    head = ("!! 头文件宏名笔误: MIPI_RX_%s 的宏名写成 XGPIO_%04d"
            % (key, declared))
    if actual is None:
        return head + "，且无法推定真实引脚（请人工核对原理图与 pinctrl 组）"
    return head + "，按 %s 解析为 GPIO%d（请核对头文件）" % (basis, actual)


def print_mipi(sections, mipi_pins=None, mipi_anomalies=None,
               modes=None, dvp_infos=None, dvp_pins=None):
    """输出 MIPI 配置分析。

    语义（依据驱动 av130/ak_mipi_controller.c:mipi_dphy_rx_lane_swap）：
      dts 第 i 个值 v 表示「逻辑 lane i 的信号来自 D-PHY 的 SENSOR_<v> 通道」。
      v 直接索引通道名表 D0/D1/D2/D3/C0/C1，不是自造的 "物理 lane 编号"。
    """
    print("\n【6】摄像头接口配置分析")
    print("-" * 78)

    modes = modes or []
    dvp_infos = dvp_infos or []
    mode_map = {m["label"]: m["mode"] for m in modes}

    # 接口模式（DVP / MIPI 二选一）
    if modes:
        for m in modes:
            print("  [%s]  接口: %s  (%s)" % (m["label"], m["mode"], m["why"]))
            if m.get("pinctrl_names"):
                print("        pinctrl-names: %s" % m["pinctrl_names"])
        print()

    dvp_here = [d for d in dvp_infos if mode_map.get(d["label"]) == "DVP"]
    mipi_here = [i for i in sections if mode_map.get(i["label"]) == "MIPI"]

    if dvp_here:
        print_dvp(dvp_here, dvp_pins)
        print()
    if not dvp_here and not mipi_here:
        print("  未找到摄像头接口配置（pinctrl-names 里没有 dvp/mipi 引脚组，"
              "也没有 csi_mipi_lane_swap / csi_dvp_din_swap）。")
        return

    if mipi_here:
        print("  MIPI lane 配置")
        print("  " + "-" * 74)
    for info in mipi_here:
            lanes = info["lanes"]
            used = [l for l in lanes if l["channel"] is not None]
            unused = [l for l in lanes if l["state"] == "不用作 MIPI"]
            swapped = [l for l in lanes if l["dndp"] == "交换 D/N"]

            print("  [%s]  %s:%d" % (info["label"], os.path.basename(info["file"]), info["line"]))
            print("    原始值: csi_mipi_lane_swap = <"
                  + " ".join(l.get("raw_text") or "?" for l in lanes) + ">")
            if info["has_dndp"]:
                print("            csi_mipi_dndp_swap = <"
                      + " ".join(str(l["dndp_raw"]) if l["dndp_raw"] is not None else "?"
                                 for l in lanes) + ">")
            print()

            # 逐 lane 明细表
            has_pins = any(l.get("pin_p") is not None for l in lanes)
            if has_pins:
                print("    %-5s %-7s %-12s %-16s %-8s %s"
                      % ("lane", "原始值", "差分对引脚", "来自 D-PHY 通道", "D/N", "说明"))
                print("    " + "-" * 82)
            else:
                print("    %-5s %-7s %-16s %-8s %s"
                      % ("lane", "原始值", "来自 D-PHY 通道", "D/N", "说明"))
                print("    " + "-" * 62)
            for l in lanes:
                raw = l.get("raw_text") or "?"
                notes = []
                if l["channel"] is not None:
                    dest = "SENSOR_" + l["channel"]
                    if l["channel"] != MIPI_DPHY_CHANNELS[l["index"]]:
                        notes.append("非默认顺序")
                elif l["state"] == "不用作 MIPI":
                    dest = "不用作 MIPI"
                    notes.append("该 lane 关闭")
                else:
                    dest = "非法值"
                    notes.append("只能填 0~5 或 0xF")
                dndp = l["dndp"] or "-"
                if l["dndp"] == "交换 D/N":
                    notes.append("差分极性对调")

                if has_pins:
                    if l.get("pin_p") is not None:
                        pins = "GPIO%d(P)/%d(N)" % (l["pin_p"], l["pin_n"]) \
                            if l.get("pin_n") is not None else "GPIO%d(P)" % l["pin_p"]
                    else:
                        pins = "-"
                    print("    %-5s %-7s %-12s %-16s %-8s %s"
                          % (l["name"], raw, pins, dest, dndp, "、".join(notes)))
                else:
                    print("    %-5s %-7s %-16s %-8s %s"
                          % (l["name"], raw, dest, dndp, "、".join(notes)))

            if not has_pins:
                print("    （头文件里没找到 MIPI_RX_LnP/LnN 的引脚定义，无法给出引脚号）")
            if mipi_anomalies:
                print()
                for k, an in sorted(mipi_anomalies.items()):
                    print("    " + _anomaly_msg(k, an))

            # 用一句话把整条链说清楚
            if used:
                print()
                print("    映射关系（逻辑 lane ← D-PHY 通道）:")
                print("      " + "；".join("%s ← %s" % (l["name"], "SENSOR_" + l["channel"])
                                           for l in used))

            # 注释里给出的写法（把它换算成数值，和实际值比对）
            if info.get("sample") and info.get("symbols") and len(info["sample"]) == len(lanes):
                name2val = {n: v for v, n in info["symbols"].items()}
                expected = [name2val.get(s) for s in info["sample"]]
                actual = [l["raw"] for l in lanes]
                print()
                print("    注释写法    : %s" % " ".join(info["sample"]))
                print("    等价数值    : <%s>" % " ".join(str(e) if e is not None else "?"
                                                         for e in expected))
                if expected != actual:
                    # 注释里的样例经常只是"默认建议"，和实际值不同是正常的，
                    # 所以这里用"供参考"的口吻，不当作错误。
                    def show(v):
                        return "不用" if v == MIPI_LANE_UNUSED else str(v)
                    diff = "、".join("%s(注释 %s / 实际 %s)"
                                    % (lanes[i]["name"], show(expected[i]), show(actual[i]))
                                    for i in range(len(actual)) if expected[i] != actual[i])
                    print("    与注释写法的差异（供参考）: " + diff)
                else:
                    print("    实际值与注释写法一致")
                legend = "  ".join("%s=%d" % (n, v) for v, n in sorted(info["symbols"].items()))
                print("    符号含义    : " + legend)

            # 汇总
            print()
            print("    概况: %d 条 lane 用作 MIPI，%d 条不用作 MIPI，%d 条 D/N 对调"
                  % (len(used), len(unused), len(swapped)))
            if unused:
                print("         不用作 MIPI: %s（这些逻辑 lane 不启用）"
                      % "、".join(l["name"] for l in unused))
            if swapped:
                print("         已交换 D/N: %s" % "、".join(l["name"] for l in swapped))

            # 是否按默认顺序接（默认 = 逻辑 Ln 走 SENSOR_Dn）
            if used:
                order = [l["channel"] for l in used]
                default = [MIPI_DPHY_CHANNELS[l["index"]] for l in used]
                if order == default:
                    print("         通道分配: 按默认顺序（%s 依次对应 %s）"
                          % ("/".join(l["name"] for l in used),
                             "->".join("SENSOR_" + c for c in order)))
                else:
                    diff = "、".join("%s 默认应走 SENSOR_%s，实际走 SENSOR_%s"
                                    % (l["name"], d, l["channel"])
                                    for l, d in zip(used, default) if l["channel"] != d)
                    print("         通道分配: 有重排 —— " + diff)
            if len(unused) and used:
                print("         提示: 只用了 %d 条 lane，需确认 sensor 的输出 lane 数与之一致"
                      % len(used))

    # 只有本板确实走 MIPI 时才做 MIPI 的结构检查
    if not mipi_here:
        return
    if mipi_anomalies:
        print()
        for k, an in sorted(mipi_anomalies.items()):
            print("    " + _anomaly_msg(k, an))
    problems = analyze_mipi(mipi_here)
    print()
    if problems:
        print("  MIPI 配置问题（必须处理）：")
        for info, msg in problems:
            print("  !! [%s] %s" % (info["label"], msg))
    else:
        print("  MIPI 结构检查通过：无 lane 重复、无越界值、数组长度正常。")
        print("  注意: 本检查只看 dts 内部自洽性；lane 顺序是否符合 sensor datasheet，")
        print("        需要人工对照手册与原理图确认。")


# ---------------------------------------------------------------- DVP 配置
# csi_dvp_din_swap：12 个值对应 DVP 的 D0~D11 数据位。
# 第 i 个值 v 表示「DVP 数据位 i 取自传感器实际输出的第 v 位」。
# 驱动把它打包成两个 32 位寄存器（具体基址/偏移各芯片不同，报告里不作说明）。
DVP_BITS = 12


def detect_interface_mode(nodes, merged):
    """判断这块板用哪种接口（二选一，不并存）。

    规则（用户指定）：
        配置了 csi_dvp_din_swap  且  pinctrl-names 里有 dvp 引脚组  ->  DVP
        其余所有情况                                              ->  MIPI

    返回 [{'label','mode':'DVP'|'MIPI','why','has_mipi_cfg','has_dvp_cfg',
            'mipi_pinctrl','dvp_pinctrl','pinctrl_names','line'}]。
    """
    out = []
    for key, node in merged.items():
        if not (key.startswith("vi") or "vi@" in key):
            continue
        names = node["props"].get("pinctrl-names")
        toks = [str(x) for x in names if str(x) not in (",", ";")] if names else []
        name_str = " ".join(toks)
        low = name_str.lower()

        dvp_pinctrl = bool(re.search(r"dvp\d*_\d+bit", low))
        mipi_pinctrl = bool(re.search(r"mipi\d*_\d+lane|mipi\d*_\d+data", low))
        has_dvp_cfg = "csi_dvp_din_swap" in node["props"]
        has_mipi_cfg = "csi_mipi_lane_swap" in node["props"]

        if has_dvp_cfg and dvp_pinctrl:
            mode = "DVP"
            why = "配置了 csi_dvp_din_swap，且 pinctrl-names 含 dvp 引脚组"
        else:
            mode = "MIPI"
            if has_mipi_cfg:
                why = "配置了 csi_mipi_lane_swap"
            elif has_dvp_cfg and not dvp_pinctrl:
                why = ("有 csi_dvp_din_swap 但 pinctrl-names 里没有 dvp 引脚组，"
                       "按 MIPI 处理")
            else:
                why = "没有 dvp 配置，按 MIPI 处理"

        out.append({"label": key, "mode": mode, "why": why,
                    "has_mipi_cfg": has_mipi_cfg, "has_dvp_cfg": has_dvp_cfg,
                    "mipi_pinctrl": mipi_pinctrl, "dvp_pinctrl": dvp_pinctrl,
                    "pinctrl_names": name_str, "line": node["line"]})
    return out


def parse_dvp_swap(nodes, dvp_pins=None):
    """找出定义 csi_dvp_din_swap 的节点，解成 DVP 位表。"""
    out = []
    for node in nodes:
        tok = node["props"].get("csi_dvp_din_swap")
        if not tok:
            continue
        bits = []
        for i, t in enumerate(tok):
            try:
                v = int(t, 0)
            except (ValueError, TypeError):
                v = None
            bits.append({"index": i, "name": "D%d" % i, "raw": v, "raw_text": t,
                         "pin": (dvp_pins or {}).get("D%d" % i)})
        out.append({"label": node["label"] or node["name"], "line": node["line"],
                    "file": node["file"], "bits": bits})
    return out


def analyze_dvp(infos):
    """DVP swap 的一致性检查。"""
    problems = []
    for info in infos:
        bits = info["bits"]
        if len(bits) != DVP_BITS:
            problems.append((info, "csi_dvp_din_swap 长度是 %d，期望 %d（D0~D11）"
                             % (len(bits), DVP_BITS)))
        seen = {}
        for b in bits:
            if b["raw"] is None:
                problems.append((info, "%s 的值无法解析" % b["name"]))
            elif not (0 <= b["raw"] < DVP_BITS):
                problems.append((info, "%s 的值 %d 越界：应在 0~%d 之间"
                                 % (b["name"], b["raw"], DVP_BITS - 1)))
            else:
                seen.setdefault(b["raw"], []).append(b["name"])
        for src, names in sorted(seen.items()):
            if len(names) > 1:
                problems.append((info, "传感器 bit%d 被多个 DVP 位同时取用：%s"
                                 % (src, "、".join(names))))
    return problems


def print_dvp(infos, dvp_pins=None):
    """输出 DVP 配置分析。"""
    print("\n  DVP 数据位配置")
    print("    " + "-" * 74)
    for info in infos:
        bits = info["bits"]
        raw_txt = " ".join(b["raw_text"] for b in bits)
        print("    [%s] %s:%d" % (info["label"], os.path.basename(info["file"]), info["line"]))
        print("      原始值: csi_dvp_din_swap = <%s>" % raw_txt)
        print()
        print("      %-5s %-7s %-14s %s"
              % ("位", "配置值", "取自传感器", "引脚"))
        print("      " + "-" * 46)
        for b in bits:
            src = "bit%d" % b["raw"] if b["raw"] is not None else "?"
            pins = "GPIO%d" % b["pin"] if b["pin"] is not None else "-"
            print("      %-5s %-7s %-14s %s"
                  % (b["name"], b["raw_text"], src, pins))
        # 概况
        if info is infos[0] and dvp_pins:
            ctrl = [("%s=GPIO%d" % (k, dvp_pins[k]))
                    for k in ("PCLK", "HSYNC", "VSYNC") if k in dvp_pins]
            if ctrl:
                print()
                print("      控制信号: " + "  ".join(ctrl))
        ident = [b for b in bits if b["raw"] is not None and b["raw"] == b["index"]]
        if len(ident) == len(bits):
            print("      概况: 顺序直通（Dn 取 bit n）")
        else:
            moved = ["%s←bit%d" % (b["name"], b["raw"])
                     for b in bits if b["raw"] is not None and b["raw"] != b["index"]]
            print("      概况: 有重排 —— " + "、".join(moved))

    problems = analyze_dvp(infos)
    print()
    if problems:
        print("    DVP 配置问题（必须处理）：")
        for info, msg in problems:
            print("    !! [%s] %s" % (info["label"], msg))
    else:
        print("    DVP 结构检查通过：长度、取值范围、位映射均正常。")


# ---------------------------------------------------------------- 输出
def main():
    ap = argparse.ArgumentParser(description="板级 DTS GPIO 配置检查（纯 DTS 分析）")
    ap.add_argument("--dts", default=None, help="板级 dts 文件名或路径")
    ap.add_argument("--project", default=".", help="项目根目录（用于定位 dts）")
    ap.add_argument("--list-dts", action="store_true", help="列出可选 dts")
    args = ap.parse_args()

    project = os.path.abspath(args.project)
    dts_dirs = glob.glob(os.path.join(project, "workbench", "chips", "*", "dts"))
    # 兜底：老 SDK（如 Sky39AV130）把板级 dts 放在 <root>/os/dtc/dts
    legacy_dir = os.path.join(project, "os", "dtc", "dts")
    if os.path.isdir(legacy_dir) and legacy_dir not in dts_dirs:
        dts_dirs.append(legacy_dir)

    if args.list_dts:
        for d in dts_dirs:
            if os.path.normpath(d) == os.path.normpath(legacy_dir):
                label = os.path.relpath(d, project)
            else:
                label = os.path.basename(os.path.dirname(d))
            print("[%s]" % label)
            for f in sorted(glob.glob(os.path.join(d, "*.dts"))):
                print("  " + os.path.basename(f))
        return 0

    if not args.dts:
        print("ERROR: 没有指定 dts。请用 --dts 指定，或用 --list-dts 查看可选项。",
              file=sys.stderr)
        return 2

    dts_path = args.dts
    if not os.path.isfile(dts_path):
        for d in dts_dirs:
            for cand in (os.path.join(d, args.dts), os.path.join(d, args.dts + ".dts")):
                if os.path.isfile(cand):
                    dts_path = cand
                    break
            if os.path.isfile(dts_path):
                break
    if not os.path.isfile(dts_path):
        print("ERROR: 找不到 %s。可用 --list-dts 查看。" % args.dts, file=sys.stderr)
        return 2

    (nodes, pin_num, pin_funcs, func_macro, header, raw_texts,
     mipi_pins, mipi_anomalies, dvp_pins) = load_dts(dts_path)
    groups = collect_groups(nodes, pin_num, pin_funcs, func_macro)
    refs, merged = find_refs(nodes)
    conflicts, owner = find_conflicts(groups, refs)
    # 摄像头接口：先在已启用的节点上判 DVP / MIPI，再各自解析
    modes = detect_interface_mode(nodes, merged)
    mode_map = {m["label"]: m["mode"] for m in modes}
    mipi_all = parse_mipi_swap(nodes, raw_texts, mipi_pins)
    mipi = [m for m in mipi_all
            if node_is_enabled(merged.get(m["label"], {"props": {}}))]
    dvp_all = parse_dvp_swap(nodes, dvp_pins)
    dvp = [d for d in dvp_all
           if node_is_enabled(merged.get(d["label"], {"props": {}}))]

    print("=" * 78)
    print("板级 dts : %s" % os.path.relpath(dts_path, project))
    print("引脚定义 : %s" % (os.path.relpath(header, project) if header else "未找到"))
    print("引脚组数 : %d    可用引脚定义: %d" % (len(groups), len(pin_funcs)))
    print("=" * 78)

    used, unused, orphan = [], [], []
    for g in groups:
        us = refs.get(g["label"], [])
        if not us:
            unused.append(g)
        elif any(r["enabled"] for r in us):
            used.append(g)
        else:
            orphan.append(g)

    # ---- 1. 生效的引脚配置
    print("\n【1】生效的引脚配置（被启用的节点引用）")
    print("-" * 78)
    for g in used:
        who = ",".join(sorted({r["node"] for r in refs[g["label"]] if r["enabled"]}))
        print("  [%s]  %s:%d   <- %s" % (g["label"], os.path.basename(g["file"]),
                                         g["line"], who))
        for e in g["entries"]:
            print("    GPIO%-3d %-16s %s" % (e["pin"], e["func_name"] or "-",
                                             format_pull(e["pull"])))
    # ---- 1b. 生效组里出现头文件未定义的功能号
    unknown_funcs = []
    for g in used:
        for e in g["entries"]:
            if e["pin"] == INVALID_PIN or e["func_num"] in (None, 0):
                continue
            avail_nums = set((e.get("available_funcs") or {}).values())
            if avail_nums and e["func_num"] not in avail_nums:
                unknown_funcs.append((g["label"], e["pin"], e["func_num"]))
    if unknown_funcs:
        print()
        print("  注：以下生效引脚配置的功能号在头文件里没有定义"
              "（可能是驱动/PHY 内部取值，也可能是头文件漏写）：")
        for lbl, pin, num in unknown_funcs:
            print("    [%s] GPIO%d = func#%d" % (lbl, pin, num))

    # ---- 2. 配置了但引用者被关闭
    if orphan:
        print("\n【2】已配置，但引用它的节点是 disabled（当前不生效）")
        print("-" * 78)
        for g in orphan:
            who = ",".join(sorted({r["node"] for r in refs[g["label"]]}))
            pins = ",".join("GPIO%d" % e["pin"] for e in g["entries"])
            print("  [%s] 行%d  <- %s(disabled)  %s" % (g["label"], g["line"], who, pins))

    # ---- 3. 完全没有被引用
    if unused:
        print("\n【3】已定义但没有任何节点引用")
        print("-" * 78)
        for g in unused:
            pins = ",".join("GPIO%d(%s)" % (e["pin"], e["func_name"] or "-")
                            for e in g["entries"])
            print("  [%s] %s:%d  %s" % (g["label"], os.path.basename(g["file"]),
                                        g["line"], pins))

    # ---- 4. GPIO 冲突
    print("\n【4】GPIO 冲突（只比较启用的节点）")
    print("-" * 78)
    hard = [c for c in conflicts if not c.get("conditional")]
    cond = [c for c in conflicts if c.get("conditional")]
    if hard:
        for c in hard:
            print("  !! GPIO%d：%s 的 %s=%s  vs  %s 的 %s=%s"
                  % (c["pin"], c["a"][0], c["a"][1], c["a"][2],
                     c["b"][0], c["b"][1], c["b"][2]))
    elif not cond:
        print("  未发现。")
    if cond:
        if hard:
            print()
        print("  -- 条件冲突：一方所在的节点有多组 pinctrl-N 备选，"
              "是否生效取决于驱动选择")
        for c in cond:
            print("  ?  GPIO%d：%s 的 %s=%s  vs  %s 的 %s=%s"
                  % (c["pin"], c["a"][0], c["a"][1], c["a"][2],
                     c["b"][0], c["b"][1], c["b"][2]))
            for alias, node, group, alts, prop in (
                    ("a", c["a"][0], c["a"][1], c["alts_a"], c["prop_a"]),
                    ("b", c["b"][0], c["b"][1], c["alts_b"], c["prop_b"])):
                if alts <= 1:
                    continue
                hint = "由 %s 引用" % prop if "+" not in prop else \
                       "被 %s 共同引用" % prop
                print("       注：%s 有 %d 个 pinctrl-N 备选组，%s %s；"
                      "驱动选定对应模式后才生效" % (node, alts, group, hint))
                mode = mode_map.get(node)
                if mode == "MIPI" and "dvp" in group:
                    print("           本板判定为 MIPI，DVP 备选组不会被选中 → 实际不构成冲突")
                elif mode == "DVP" and "mipi" in group:
                    print("           本板判定为 DVP，MIPI 备选组不会被选中 → 实际不构成冲突")

    # ---- 5. 每根引脚的复用功能候选表（只列当前真正生效的引脚）
    print("\n【5】当前生效引脚的可用功能（改造引脚时的参考）")
    print("-" * 78)
    cur_func = {}        # pin -> 当前功能名（只取生效组）
    for g in used:
        for e in g["entries"]:
            if e["pin"] != INVALID_PIN:
                cur_func.setdefault(e["pin"], e["func_name"])
    for pin in sorted(cur_func):
        avail = pin_funcs.get(pin, {})
        opts = ", ".join("%s(%d)" % (k, v)
                         for k, v in sorted(avail.items(), key=lambda x: x[1]))
        print("  GPIO%-3d 现为 %-16s 可选: %s"
              % (pin, cur_func[pin] or "-", opts or "宏表缺失"))

    # ---- 6. MIPI 接口配置
    print_mipi(mipi, mipi_pins, mipi_anomalies,
               modes=modes, dvp_infos=dvp, dvp_pins=dvp_pins)

    # ---- 7. 检查清单
    print("\n【7】检查清单")
    print("-" * 78)
    items = []
    if hard:
        items.append("[ ] 解决 %d 处 GPIO 硬冲突（见第 4 节）：关掉不需要的那个功能，"
                     "把它对应节点的 status 改成 \"disabled\"" % len(hard))
    if cond:
        items.append("[ ] 核对 %d 处 GPIO 条件冲突（见第 4 节）：确认驱动实际选中的"
                     "pinctrl-N 是否与之冲突" % len(cond))
    if orphan:
        items.append("[ ] %d 个引脚组被 disabled 节点引用：若本板不使用该功能，"
                     "可一并删除；若要用，把节点 status 改回 \"okay\"" % len(orphan))
    if unused:
        items.append("[ ] %d 个引脚组已定义但无人引用：确认是预留还是漏写 pinctrl-N"
                     % len(unused))
    nopull = [e for g in used for e in g["entries"]
              if e["pull"]["raw"] in (None, 0)]
    if nopull:
        items.append("[ ] %d 根生效引脚没有上下拉配置（anyka,pull 为 0 或缺失），"
                     "确认是否符合硬件要求" % len(nopull))
    mipi_problems = analyze_mipi(mipi)
    if mipi_problems:
        items.append("[ ] MIPI lane 配置有 %d 处问题（见第 6 节）：lane 重复、越界或数组长度不对"
                     % len(mipi_problems))
    dvp_problems = analyze_dvp(dvp)
    if dvp_problems:
        items.append("[ ] DVP 配置有 %d 处问题（见第 6 节）：位数不对、越界或传感器位重复取用"
                     % len(dvp_problems))
    for m in modes:
        if m["mode"] == "MIPI" and m["has_dvp_cfg"] and not m["dvp_pinctrl"]:
            items.append("[ ] %s 有 csi_dvp_din_swap 但 pinctrl 里没有 dvp 引脚组，"
                         "已按 MIPI 处理 —— 确认是否符合预期" % m["label"])
    if not items:
        items.append("[OK] 未发现明显问题。")
    for it in items:
        print("  " + it)
    print("\n" + "=" * 78)
    return 0


if __name__ == "__main__":
    sys.exit(main())
