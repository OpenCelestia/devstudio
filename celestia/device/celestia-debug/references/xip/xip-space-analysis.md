---
name: xip-space-analysis
description: 分析 130c(AK3918AV130 / sky130c)XIP(remap 按需换页)的 DDR 空间: app/内核 XIP 池大小与拆分、与 DMA/DTB/minisys 等预留区是否重叠(含 uboot 经 fdtcontroladdr 传入的 DTB 地址)、内核 post_load 与 app text 的换页工作集, 以及运行期 xip_stat 驱逐速率判读; 最后输出完整 DDR 内存布局图。当用户说"xip 分区空间分析""xip 池够不够""remap 池大小评估""XIP 分区调整前分析""看下 xip_stat 的空间余量""app/kern 池占用"等时使用——即使没明说 skill 也要触发。默认只分析; 客户要求调整时可用 --plan 出方案、--apply 落地并自动复查。兼容开发树(workbench/)与客户交付 SDK(扁平布局); 取证严格限定在当前工程根内, 不跨目录找源码。
---

# 130c XIP 分区空间分析

逐层算出「XIP 空间」的真实占用并校验自洽性。**默认只读**; 客户要调整时, 先 `--plan` 给方案, 用户确认后再 `--apply` 落地并自动复查。

## 1. 先跑扫描(确定性部分全部交给脚本)

```
python3 ~/.claude/skills/xip-space-analysis/scripts/xip_space_scan.py
```

- 默认从 cwd 向上找工程根, 也可 `--root <path>`。
- **裸跑只列清单**, 不自动分析。**主清单是 dts**(改配置改的就是它; dtb 只是它的编译产物):
  1. `0.`  `os/dtc/dts/*.dts` —— 分析入口, 标出是否已编译
  2. `0.2` `image/*.dtb` —— 仅作交叉核对附表
  3. `0.3` `tools/burntool/config_*.txt` —— 烧录配置, 决定真实 fdtcontroladdr
- **必须由用户指定分析对象 —— 绝不允许替用户挑**:
  跑完清单后, 把清单给用户看, 请用户回复要分析的编号; **不要**根据"当前烧录套件"、"默认那份"、"最可能的一份"自行推断并直接开跑。用户没给编号之前, 分析阶段一步都不要走。
- 用户指定后才能开始:
  - `--dts 3` — **主用**;自动顺 `#include` 链找到真正的 `sky_ak3918av130*.dtsi` 布局源, 并匹配同名 dtb 交叉核对
  - `--dtb 3` / `--dtb 3,5` — 按编译产物选(备用路径, 仅在需要直接核对某份 dtb 时用)
  - `--bt 4` — 指定烧录配置 `config_*.txt`;其 ENV 镜像就是真正烧进 flash 的环境变量, fdtcontroladdr 由此取得
- `--plan` 基于检查结果生成**调整方案**(要改哪个宏/改到什么值), 不碰文件。
- `--apply <ID>` **落地方案**: 先备份 `.bak` → 改 dtsi 宏 / env 行 → **自动整体重跑复查**, 输出改后的布局与新结论。
- `--verify` 用编译产物(`nm`/`readelf`/`dtc`)复核脚本解析(见 §2.5)。
- `--list-dtb` 只列清单; `--json out.json` 出机器可读结果。
- 有 `FAIL` 时退出码 1。**FAIL 必须逐条向用户报告**, 不要自行改。
- **自选禁令**: 即使用户说"跑一下 xip 分析", 也先列清单再等用户选编号; 不得用 `--dts`/`--dtb`/`--bt` 的默认值开跑。违反过(实际发生过: 自查用 burntool 当前套件直接跑了 dts #3, 用户明确表示"我没选啊")。

脚本输出分:0.清单(dts 主) / A.DDR 池 / B.工作集 / B2.运行期 / C.XIP 与其它预留区冲突 / D.完整 DDR 布局 / E.自校验 / 结论。

### 1.1 两种工程布局(自动探测)

| 布局 | 识别标志 | 路径 |
|---|---|---|
| `dev` 开发树 | 有 `workbench/config.mk` | `workbench/chips/<chip>/{dts,configs/{env,burntool}}`、`workbench/workspace/image` |
| `sdk` 客户交付 | 根有 `config.mk` + `image/` + `os/` | dtsi 在 `os/dtc/dts/`(**已 prepare**, status 已翻转)、env 在 `tools/envtool/`、烧录镜像在 `tools/burntool/` |

客户 SDK(如 `sky130c/test/gw_ws75_2/sdk`)是**预编译交付版**: 没有 `workbench/`, 没有 `aos_bengine` 源码, 因此 `REMAP_MAX_PAGE_CNT` 查不到(脚本只 WARN, 该上限用嵌入式知识判断: 当前默认 512 页/2MB)。SDK 的 dtsi 是构建时 prepare 过的副本, **`status` 已是最终值**(不像 dev 树里源 dtsi 全 disabled), 直接看 status 即可判断运行时是否预留。

### 1.2 取证范围:**只在当前工程根内**(硬约束)

分析客户 SDK(`sdk` 布局)时,**SDK 里没有的东西就是没有**, 绝不跳到父目录/兄弟目录去取:

- ❌ 不许 `grep -r ~/ak39av130/sky130c/os/aos_bengine/`、`sed -n .../sky130c/os/...` 这类"回开发树找源码"
- ❌ 不许把开发树的 `remap_pool.c` / `REMAP_MAX_PAGE_CNT` / `workbench/` 路径当成 SDK 的事实引用
- ❌ 不许用开发树的 dtsi/env 去解释 SDK 板上跑的东西

**为什么**: 交付 SDK 是独立构建的快照, 与开发树版本可能不同。拿开发树源码解释 SDK 行为, 结论看似完整实则不可靠, 而且会把用户引到错误的排查方向(实际发生过的坑: 分析了半天 sky130c 的源码, 而问题在 sdk 自己的 dtb/分区表)。

**SDK 常见缺项及正确处理**:

| SDK 缺什么 | 正确处理 |
|---|---|
| `os/aos_bengine/`(remap_pool.c、`REMAP_MAX_PAGE_CNT`、`REMAP_MAX_EVAL`) | 明确报「SDK 未附 bengine 源码, 该上限未校验」; 池总和只做页数罗列与"按 130c 常见默认 512 页上限"的**假设性**提示, 并标注未经本 SDK 核实 |
| `workbench/`(chips/configs/env、build_dtb.sh) | 用 SDK 自己的 `tools/envtool/`、`tools/burntool/`、`os/dtc/dts/` |
| `aos.map` 之外的构建脚本 | 有 `image/aos.map` 和 `image/aos.elf` 就够算工作集, 不需要构建脚本 |

**脚本行为**: `xip_space_scan.py` 已按此约束实现 —— 找不到根时只**列出邻近候选**并让你用 `--root` 选, 不会自动跳进去; 给 `--root` 后所有读取都在该目录内。

自己动手时的对应做法:

```bash
# ✅ 正确: 明确指向 SDK
cd <sdk>
grep -rn "REMAP_MAX_PAGE_CNT" .          # 找不到就是找不到, 如实说
python3 ~/.claude/skills/xip-space-analysis/scripts/xip_space_scan.py --dtb 3

# ❌ 错误: 越界去开发树找
grep -rn "REMAP_MAX_PAGE_CNT" ~/ak39av130/sky130c/os/
```

## 2. 空间模型(源码核实, 判断时以此为准)

### 2.1 数据分层(脚本 A/B/C 段对应)

| 层 | 内容 | 唯一数据源 |
|---|---|---|
| A. DDR 预留池 | app 池 `XIP_MEMORY_*` + 内核池 `K_XIP_MEMORY_*` | `workbench/chips/AK3918AV130/dts/sky_ak3918av130{,_16m,_32m,_16m_1mp}.dtsi` |
| B. 换页工作集 | 内核 post_load swap range; app text+rodata | `workbench/workspace/image/aos.map` 符号; app ELF 的 `.preamble` |
| C. 预留区冲突 | XIP 池 vs DMA/DTB/minisys/内核 | 同目录 dtsi 的 `reserved-memory` 各节点 + env 的 `fdtcontroladdr` |

### 2.2 A 层要点

- 池大小**单源**在 dtsi; `remap_pool_init()` 启动时按 compatible 读节点 → `be_notice("remap_pool: kern base=... pages=...")`(启动日志可核对)。
- 槽表上限 `REMAP_MAX_PAGE_CNT=512`(2MB), 定义在 `os/aos_bengine/include/remap_pool_priv.h`。两池页数之和超 512 时 `remap_pool_init` **截断 app 池保内核池**(不报错, 只 notice)。
- `REMAP_MAX_EVAL=16`: 被驱逐页先进 EVAL 缓冲(数据留 DDR、只解映射), 这部分槽算 used 不常映射。
- 节点 `status` 在 dtsi 里写死 `disabled`, **由 `workbench/scripts/build_dtb.sh` 在构建时按 `CONFIG_XIP` / `CONFIG_XIP_KERNEL` 翻成 okay**, 且只改 workspace 拷贝(`workspace/os/dtc/`)。所以"dtsi 里 disabled"不代表运行时不预留。
- 单池模式(`CONFIG_XIP=y` + `CONFIG_XIP_KERNEL=n`): 内核池节点保持 disabled, 那块 DDR **回归 k_phymm**, 不浪费; 但 dtsi 里 `K_XIP_MEMORY_*` 宏仍在, 别误读成已预留。
- 内核池按**虚拟地址**路由(`>= PHY_ADDR_START`), 不是按 pid; app 池反之。
- 内核 pinned 区(`__post_pinned_text/rodata`, 由 `link.ld.S` 指定 venc/akv_encode 等库)常驻池内**不可驱逐**, 占池但不参与换页——评估可用槽要扣掉。

### 2.3 池大小能不能改?能改,但有硬上限

**能改,且不用重编内核**:池大小是运行期从 DTB 读的(`remap_pool_init()` 调 `of_find_compatible_node` + `of_get_address`), 改 dtsi 宏 → 重编 DTB → 烧 DTB 分区即可。

四条硬约束(已从预编译库反汇编 **实证**, 不是推测):

| 约束 | 值 | 证据 |
|---|---|---|
| 两池总页数上限 | **512 页 / 2MB** | `libbengine_app.a` 中 `remap_pool_init`: `movs r6,#128; lsls r6,#2` = 512; 超出则**静默截断 app 池**(仅打 notice) |
| 单池下限 | 1 页 / 4KB | 同函数 `cmp r2,#0x4000` 才接受 size |
| 起点 | app 池基址固定, 且 ≥ `_heap_end` | 否则踩内核 bss/堆 |
| 终点 | 不得越过 `DMA_MEMORY_BASE` | ion carveout 起点 |

> `REMAP_MAX_PAGE_CNT` 在交付 SDK 的源码里查不到(SDK 不带 bengine 源码), 但可从上表的预编译库反汇编取证。**该上限若要改, 必须改库源码重编 `libbengine*.a`** —— SDK 用户做不到, 只能在上限内调整拆分。

**链式效应**: `K_XIP_MEMORY_BASE = XIP_MEMORY_BASE + XIP_MEMORY_SIZE`, `DTB_MEMORY_BASE = K_XIP_MEMORY_BASE + K_XIP_MEMORY_SIZE` —— 改 app 池会把内核池、DTB 节点整体后推, 必须复算终点是否越过 DMA。

给客户做容量规划时, 先算三步:

1. 可用窗口 = `DMA_MEMORY_BASE - XIP_MEMORY_BASE`
2. 若保留 `dtb_reserved`, 窗口还要再扣掉它
3. 新 app + 新 kern ≤ min(512 页, 窗口/4KB)

### 2.4 换页工作集(B 层)

- 内核 swap range = `[__post_load_start, __post_data_start)`, 由 `os/kernel/vendor/anyka/soc/aos/post_load.c` 注册为 ASID=0(pid 0), boot 时**全量 evict** 后 `k_phymm_unreserve` 归还 DDR。
- app 换页范围 = `.preamble` 里的 `text_start..text_end`(text+rodata, 只读); `data/bss` 常驻不进池。app text 头部 `CONFIG_REMAP_PIN_TEXT_HEAD=32KB` 恒 pinned。
- 工作集 > 池 **是设计常态**(池是工作集缓存, 不是全量副本), 本身不算问题; 是否够用要看运行期驱逐速率。

### 2.5 与其它 DDR 预留区的冲突(核心)

XIP 池是 DDR 里的预留区, 必须与其它预留区(都来自同一个 dtsi 的 `reserved-memory`)互不重叠。脚本逐对比较, **只有双方 `status=okay` 才算真冲突**; disabled 节点不占 DDR, 只做提示。

要一并核对的区:

| 区 | compatible / 节点 | 说明 |
|---|---|---|
| app XIP 池 | `anyka,xip-pool` / `xip_reserved` | app 代码页换页 |
| 内核 XIP 池 | `anyka,k-xip-pool` / `k_xip_reserved` | 内核 post_load 换页; 单池模式下 disabled |
| ion DMA | `dma_reserved` | 内核不知道的 carveout |
| DTB 预留 | `anyka,dtb-reserved` / `dtb_reserved` | 某些变体才有 |
| 从核 | `minisys_reserved` | 从核裸机程序 |

**DTB 地址的特殊之处(易错点)**: dtsi 里的 `dtb_reserved` 节点和 uboot 实际放 DTB 的地址**不是一回事**。
真实链路是:

```
uboot env: fdtcontroladdr 0x805F0000
  → read_dtb: sf read ${fdtcontroladdr} ${dtb_offset} ${dtb_size}
  → bootm ${loadaddr} - ${fdtcontroladdr}
  → 内核 __atags_pointer = 该地址 → of_fdt_unflatten_tree()
```

所以必须**单独核对 fdtcontroladdr 是否落在任一 XIP 池内**。实测 SDK 16m_1mp: `fdtcontroladdr 0x805F0000` 正落在 `k_xip_reserved [0x80570000,0x80640000)` 内 —— 当前 `CONFIG_XIP_KERNEL=n` 使该节点 disabled 才没炸, 一旦开内核池就会覆盖 DTB。

**为什么必须指定 `--bt`**: 烧录配置是这条链的起点 ——

```
① config_*.txt   ──download_to_nand2/3 指定──▶  ② ENV 镜像(env_*.img)
                                                  │ 这才是真正写进 flash 的环境变量
                                                  ▼
                                              ③ fdtcontroladdr = 0x805F0000
                                                  │ uboot read_dtb 把 DTB 读到这里
                                                  ▼
                                              ④ bootm ${loadaddr} - ${fdtcontroladdr}
                                                  ▼
                                              ⑤ 内核 __atags_pointer → of_fdt_unflatten_tree()
```

**要比对 XIP 池的是 ③ 这个地址**, 不是 dtsi 里的 `dtb_reserved` 节点 —— 两者可以完全不同(实测: 节点在 0x80640000, 实际 DTB 在 0x805F0000)。

脚本在不带 `--bt` 时会退回自动匹配的 env 文件, 但**输出里会明确标注「未经烧录配置确认, 仅供参考」**; 只有显式给了 `--bt <编号>` 才显示「已指定, 链条完整」。env 文件是混合编码(ASCII 的 `key=value` + 尾部 UTF-16LE 旧数据), 解码要能容忍。

**三类容易漏掉的检查**(脚本已实现, 判读时要点出来):

| 检查 | 含义 | 典型现象 |
|---|---|---|
| **无效保护** | `dtb_reserved` 节点守护的地址 ≠ uboot 实际放 DTB 的地址 | 该节点保护了一块没人用的内存, 真正的 DTB 地址反而裸奔; 基线 dtsi 根本没有这个节点 |
| **池越进 DMA** | 池结束 > `DMA_MEMORY_BASE`, 即使该节点 disabled | 现在不炸, 一旦启用池就与 ion 冲突 |
| **注释/布局图过期** | 宏改过但 `/* N x 4KB slots */` 或文件头布局图未同步 | 注释当数据源会得出错误结论 |

> 后两类都是"改了但没改全"的典型: 扩池后 `K_XIP_MEMORY_BASE`/`DTB_MEMORY_BASE` 自动后推, 但 `DMA_MEMORY_BASE` 是写死的, 容易忘记同步。**dtsi 里的注释和布局图一律不能当数据源**, 用脚本扫宏。

### 2.6 输出完整 DDR 布局

分析末尾打印从 DDR 基址到顶的完整布局表(地址/区间/大小/用途), 标出各 XIP 池、DMA、DTB、minisys、内核静态段、空闲区, 并在图上标出 `★ uboot → 内核 dtb 指针` 落在哪个区间。这是给人看的最终结果, 必须无缺漏地覆盖整个 DDR 范围。

### 2.7 `--verify` 做了什么

每一项都用**另一条独立路径**读同一个事实, 不一致即 FAIL:

| 比对 | 方法 |
|---|---|
| aos.map 符号 vs 实际 ELF | `arm-none-eabi-nm aos.elf`, 与 map 里解析的 post_load 边界逐值比对 |
| app `.preamble` vs 段表 | `readelf -S`, `.preamble` 的 Addr 应等于 preamble.text_start; 段末不得超出描述范围 |
| dtsi 源码 vs 编译后 dtb | `dtc -I dtb -O dts`, 比对池 base/size/size, 并校验 **status 门控**是否符合 `CONFIG_XIP`/`CONFIG_XIP_KERNEL` |

内核 dtb 的定位以 **burntool txt 里写的 dtb 文件名**为准 —— `CONFIG_DTB_NAME` 只管 U-Boot 的 dtb, 不是内核 DTB。

### 2.8 调整能力(客户需要改配置时)

skill 不只做只读分析 —— 客户提出要调整时, 用 `--plan` / `--apply`:

```bash
# 1) 看有哪些方案(不碰文件)
xip_space_scan.py --dts 3 --bt 4 --plan

# 2) 选一条落地, 自动复查
xip_space_scan.py --dts 3 --bt 4 --apply B
```

方案由当前布局自动推导, 每条都写明**根因 + 具体宏改动 + 代价**。实测(客户 `_16m_1mp`)给出的三条:

| ID | 方案 | 改动 |
|---|---|---|
| **Z** | **删除非基线节点(最干净)** | 整块删掉客户自定义的 `dtb_reserved` 等节点 |
| A | 把该节点移出 DMA 区 | `DTB_MEMORY_BASE` → DMA 之后 |
| B | 避开 `fdtcontroladdr` | `K_XIP_MEMORY_BASE` 上移(保 app 池)或缩 `XIP_MEMORY_SIZE`(空间不足时) |
| C | 改 uboot 的 DTB 放置地址 | env 的 `fdtcontroladdr`(不动池) |

**方案 Z 的适用条件**(脚本自动判断): 该节点**非基线**(开发工程 dtsi 没有), 且内核未引用其 compatible。删除前务必先核实内核依赖:

```bash
grep -rn "dtb-reserved\|dtb_reserved" os/kernel/     # 应无结果
grep -c "dtb-reserved" image/aos.bin                  # 应为 0
```

**安全约束**(脚本内置, 审计时要能说清):

- 无 `eval`/`exec` —— dtsi 宏算式由手写递归下降解析器求值, 只认整数与 `+ - ( )`。
- 所有外部命令(`dtc`/`nm`/`readelf`)都是 `subprocess.run([列表], shell=False)`, 不拼 shell 字符串。
- `--apply` 的写入目标必须落在工程根内, 越界直接拒绝。
- 全程只读工程内文件, 不联网。

**硬性规则**:

1. `--apply` 前**一定要先备份**(脚本已做 `.bak`); 用户明确要求才执行 apply。删除节点尤其要先备份。
2. 改的是 **dtsi 源文件**; 必须提醒用户**重新 build dtb 并烧 DTB 分区**才在板上生效, 编译产物不会自动更新。
3. 只改方案里列出的宏, 不顺手改别的。
4. 改完必须重跑复查并把**改后的布局/结论**给用户看, 而不是只贴"成功"。
5. 客户自定义节点(`dtb_reserved` 等非基线节点)的改动, 要在结论里标明这是客户侧配置, 不影响基线工程。

## 3. 判读规则(脚本给数, 你给结论)

按顺序回答这三个问题, 每条结论都要附数据来源:

1. **池预留是否自洽?**
   - 对齐: base/size 必须 4K 整页。
   - 上限: `kern+app <= 512` 页; 接近时提醒"再扩就截断 app 池或要改 `REMAP_MAX_PAGE_CNT`(改它要重编 remap 库)"。
   - 越界/重叠: 池必须落在 DDR 范围内、不与 dma_reserved/minisys_reserved 重叠、起点不低于 `_heap_end`(否则踩内核 .bss/堆)。
     **重叠只在双方 `status=okay` 时才是真冲突**; 与 disabled 节点重叠不预留、只算 INFO(脚本已按此区分)。
   - 池总和超 512 页不报错, 只截断 app 池 —— 必须主动提醒。
   - **池结束是否越过 `DMA_MEMORY_BASE`**(即使对应节点 disabled 也要报, 开池即冲突)。
   - **非基线节点**: `dtb_reserved` 等客户自加的节点要单独标注, 它的冲突与基线无关。
   - 与当前 `CONFIG_DDR_16M/32M` 对应的是哪份 dtsi。四份 dtsi 各有一份**独立的** reserved-memory 块(互不 include), 池值**可能不同**(基线三份 192 页, 客户 `_16m_1mp` 改成了 272 页)。改某一变体时, 想同步就逐份改, 不想同步就别乱动 —— 不要假定它们一致。

2. **池相对工作集是什么关系?**
   - `kern 池页数` vs `post_load 页数`、`app 池页数` vs `app text 页数`。
   - 池明显偏小时不说"必须扩", 说"稳态必有驱逐, 看运行期数据定"; 池远大于工作集时指出 DDR 被白占(可让给 k_phymm/ion)。
   - 扣掉 pinned 页再算可换槽。

3. **运行期驱逐是否可接受?**(有 `--xip-log` 时)
   - `evict/swap_in ≈ 1` 且速率高(脚本阈值 >50 次/s) → 池不足或热点过窄。
   - `hot/total` 高 + evict 高 → LFU 起作用但池仍紧(热页不反复踢, 冷页进进出出)。
   - 仍有 `free` 槽却持续驱逐 → 疑似 pin 过多或策略问题, 不是池大小问题。
   - **日志槽数 ≠ 当前 dtsi 页数**时必须声明"日志与 DTB 不同批, 结论不能直接套用"。

## 4. 交叉验证(结论落地前)

| 想确认 | 怎么确认 |
|---|---|
| 池运行时真实大小 | 启动日志 `remap_pool: kern base=0x… pages=… | app base=0x… pages=…` |
| 池计入 reserved | 串口 `meminfo` 的 `3.6 xip pool : kern N KB  app N KB` |
| 池是否真的没预留 | `meminfo` 3.6 显示 0 → 节点 disabled 或 XIP 关 |
| post_load 实际大小 | 启动日志 `kernel post_load swap (demand-paged): range=… (N pages)` |
| 工作集与池的差距 | 串口 `xip_stat` 反复采样(`xip_stat -n 5`), 看 used/free/hot 与 evict 增长 |
| uboot 传入的 DTB 实际地址 | 串口 uboot 阶段 `printenv fdtcontroladdr`; 内核启动后 `meminfo` 3.5 |

有 MCP(`x2_firmware` + `ak_serial`)时按 CLAUDE.md 的闭环自己烧—跑—读; 无 MCP 时把需要用户执行的动作列清楚, 用用户回传的串口结果继续分析。

## 5. 输出格式

分析报告用表 + 列表, 至少包含:

```
0. 清单     dts 列表 / dtb 列表(带池大小) / config_*.txt 列表 —— 由用户选
A. 池配置   app 池 | kern 池 | 页数 | 与 CONFIG_XIP(_KERNEL) 是否符合
B. 工作集   post_load 页数 / app text 页数 / pinned 页数 / 与池的对比
C. 冲突     预留区两两重叠 + uboot 传入 DTB 地址是否落在 XIP 池内
D. 布局     完整 DDR 内存布局图(含 ★ DTB 指针落点)
结论        FAIL 逐条 / 风险 / 可动与不可动的边界
```

结论里明确区分**事实**(脚本算出、源码可查)与**判断**(需要运行期数据才能定), 后者写清"要什么数据、怎么取"。
多选时按 dtb 分节输出; **不同 dtb 的问题不要在结论间串味**(某份 dtsi 的 overlap 只属于它)。

## 6. 常见误读(踩过的坑)

- `workbench/scripts/build_uboot.sh` 注释说 minisys 在 16m `0x80538000`, 实际 dtsi 是 `0x80458000` —— **以 dtsi 为准**, 脚本注释会过期。
- `os/kernel/kernel/core/bengine/remap_design.md` 里写 `K_REMAP_MEMORY_SIZE=0xA0000`(640KB/160页)、`REMAP_MAX_EVAL=8`, 与当前代码(`0xD0000`/208页、`16`)**不符**; 旧名 `REMAP_MEMORY_*`/`remap_reserved` 也已改名 `XIP_MEMORY_*`/`xip_reserved`。文档别当数据源, 用脚本扫 dtsi。
- dts/ 目录下四份 `sky_ak3918av130*.dtsi` 各有一份完整 reserved-memory 块, 改池要四份一起改。
- 池大小与 `meminfo` 的"3.6 sum"直接相关: 扩池 = 少给 phymm 这么多 DDR, 会影响 app 可用内存 —— 报结论时一并说明代价。
- **各变体的池值可以不同**, 别假定四份 dtsi 一致: 实测 `sky_ak3918av130_16m_1mp.dtsi` 在客户 SDK 里是 app 池 0x110000(272 页)+ `dtb_reserved` 节点, 与其余三份(0xC0000/192 页)不同。改池时逐份确认。
- 客户 SDK 常见真实缺陷(脚本已能抓到): `dtb_reserved` 落进 `dma_reserved` 区(ion 分配会踩 DTB)、`dtb_reserved` 保护的地址并非 uboot 实际 DTB 地址、扩池后 DMA 基址未同步。这类问题**不体现在单个宏上**, 必须跨节点/跨产物校验 —— 所以 `--verify` 建议默认开启。
- 交付 SDK 的 `image/` 里可能只有 `user.elf` 而烧录镜像在 `tools/burntool/`, 脚本会自动回退查找。
