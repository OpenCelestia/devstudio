# 口径对账——公式与坑清单

来源：`workbench/docs/meminfo_design.md`（口径定义原始出处）+ 板实测验算。

## ⚠️ meminfo 3.1 的 "in xip pool" 后缀会误报

`meminfo` 打印 3.1 时：

```c
/* u_mm_debug.c:1441 */
print("   3.1 post_load image : %d KB (text %d rodata %d pad %d%s)",
      (int)r3_1, ..., (a.remap_app_pool > 0) ? ", in xip pool" : "");
```

**判据用的是 `remap_app_pool`（app 侧 xip 池）**，与内核 post_load 代码是否换出**无关**。

后果：`CONFIG_XIP=y` + `CONFIG_XIP_KERNEL=n` 时会出现
`3.1 post_load image : 2008 KB (... , in xip pool)` —— **值 2008 说明代码全常驻 DDR，
后缀却是错的**（应为换出时 r3_1=0，根本不打印这么大）。

**正确判据**（三选一）：

| 判据 | 说明 |
|------|------|
| `3.1` 的值 | 约 2,000KB = 常驻占 DDR；≈0 = 已换出 |
| 启动日志 `post_load text DDR reclaimed` | 有 = 已归还 phymm |
| `CONFIG_XIP_KERNEL` | =y 才换出；=n 常驻 |

复现实证（DDR16M / `XIP=y` / `XIP_KERNEL=n`）：
```
3.1 post_load image : 2008 KB (text 1607 rodata 400 pad 0, in xip pool)   ← 后缀错，2008 才是真相
启动日志无 "post_load text DDR reclaimed"                                ← 印证未归还
```

## 三个"Used"不是一个东西

| 命令 | 字段 | 口径 |
|------|------|------|
| `free` | UsedSize | **物理已映射 − app堆已映射未分配**（用户实际可用性视角） |
| `phymm` / `meminfo 2.allocated` | UsedSize | **物理已分配 used_all**（phymm 池主账本） |
| `kfree` / `meminfo 4.4` | [HEAP] UsedSize | **内核堆逻辑已分配** g_kmm_head->used_size（含 extend，不含 [POOL]/[LARGE]） |
| `dumpsys mm` | [HEAP] UsedSz | **app 堆逻辑已分配**（app 自己的 g_kmm_head，与内核堆是两个堆） |

换算关系：

```
free.UsedSize = phymm.used_all − 已映射未分配
已映射未分配 = max(0, app_heap_phys − static_used) + (extend_total − extend_used)

Memory used 分解式（账本闭合）：
free.UsedSize ≈ Reserved(3.8) + KERNEL Sum(4.1+4.2) + App Sum(5)
实测残差应 ≤ 几 KB（KB 取整级）
```

**为什么 free 不直接减 g_kmm_head->free_size**：静态堆走 demand paging，逻辑空闲大部分未映射物理页、从未计入 used_all，直接减会把没占的内存也减掉（曾致刚启动 UsedSize < ReservedSz 的倒挂）。正确扣法是上面的 `heap_mapped_unused`（`u_mm_debug.c`，meminfo syscall 遍历 asid=1 页表取 app_heap_phys + `kmm_region_stat()` 区分静态堆/extend 统计）。

## 归并公式（报告主表，按 ion / 内核 / 应用）

报告主表按 **ion / 内核 / 应用** 三类 × **静态 / 动态** 出，四项校验必须全过。

```
多媒体保留区(ion) = meminfo 3.4 左列（reserve，已计入 ReservedSz）
                    [池内已用 = 括号内 actual，单列作使用率]

内核-静态         = meminfo 3.8 − ion
                    = 3.1 代码 + 3.2 data/bss + 3.3 页表 + 3.6 分页池 + 3.7 堆容量

内核-动态         = phymm KERNEL 行 SumSize
                    = 4.1 ExHeap(extend) + 4.2 内核 DMA

应用-静态         = meminfo 5.1（data + bss）
应用-动态         = meminfo 5.3（app 堆，含 [LARGE]）
空闲             = phymm TotalSize − UsedSize

不计入：meminfo 1 Resident（preload 段在 phymm 池外）
```

### 三个易错点

| 坑 | 正确做法 | 错误做法 |
|----|---------|---------|
| **ion 用哪个数** | 主表用 **reserve**（已计入 ReservedSz）；actual 单列作池内使用率 | 用 actual 参与合计 → 账本差 214KB 对不上 |
| **内核堆是否重复计** | 静态 = 3.7 堆**容量**；动态 = 4.1 extend（不含堆内已用） | 把 `kfree` 的 UsedSize 再加一次（它是池内使用率，会重复计） |
| **ReservedSz 归属** | 除 ion 外全部归「内核-静态」 | 把 ion 当"多媒体"、其余散落各处，账目不闭合 |

### 实测样例（AK3918AV130 / DDR16M / RTSP 单目 720p 双码流）

```
                        DDR 16,152 KB
  多媒体保留区(ion)   5,972  37.0%   池内已用 96.4%（余 214KB）
  内核 - 静态        4,376  27.1%   代码2,008 + 堆1,024 + xip768 + data476 + 页表100
  内核 - 动态          476   2.9%   extend264 + DMA212
  应用 - 静态          440   2.7%   data248 + bss192
  应用 - 动态        1,864  11.5%   堆888 + large976
  ─────────────────────────────────
  已用小计          13,128  81.3%
  空闲               3,024  18.7%
  合计              16,152 100.0%

四项校验：
  ① 13,128 == meminfo 2.used                                   ✅
  ② 13,128 + 3,024 = 16,152 == phymm TotalSize                 ✅
  ③ 5,972 + 4,376 = 10,348 == phymm ReservedSz                 ✅
  ④ 476 == phymm KERNEL SumSize                                ✅
```


## 板实测例（2026-11-26，DDR16M 720p，空载+usb0）

```
free.UsedSize          = 10855704 B (10857 KB)
phymm.used_all         = 10862592 B (10863 KB)
差 10688 B             = 已映射未分配 ✓
meminfo: allocated 10608 / used 10601（差 7 KB 取整）
分解: Reserved 10284 + KERNEL 0 + App 317 ≈ 10601 ✓（残差 0）
```

## KERNEL Sum = ExHeap + DMA（无 image 列）

- 内核镜像走 reserve（§3），不进 used_detail 的 image 统计，故 KERNEL 行 image 列恒 `/`
- §4.4 HEAP used 是 kfree [HEAP] **UsedSize** 同源（g_kmm_head->used_size）
- **[POOL]/[LARGE] 不进 4.4**：[POOL] 是 mblk 定长池；[LARGE] 是整页大块分配器。4.4 只含 TLF 堆（含 extend 扩展区）

## App Sum 口径（自定义近似账本）

```
App Sum = statics(5.1) + HEAP phys used(5.3)
5.3 = min(static_used, app_heap_phys) + extend_used + large_total
```

- static_used 须**钳到 app_heap_phys**：static_used 是 kmm 逻辑量，含"malloc 了但从未写入"的块（无 demand 物理页、不占 phymm），不钳会虚高（实测 rtsp 下虚高 286KB）
- 5.3 与 5.5（HEAP phys 已映射物理）之差 = 已映射未分配（与 free 扣除项一致）
- remap/xip 开（CONFIG_XIP=y）时 app text/rodata 在 xip 池（3.6），5.1 statics 里 text=0

## ion / DMA 的坑

- **ion 不走 phymm DMA 通道**（ion-type=1，DTB 预留）：`phymm` 的 DMASize 列看不到 ion 占用；ion 独立账本看 `ion_dump`（total/used/free）
- `meminfo 3.4 ion region` 的 `reserve` 是 DTB 预留总量（恒定），`actual` 才是当前实际分配（= ion_dump 的 used）
- DDR16M 配置 ion reserve ≈ 5972 KB，DDR64M（默认）约 64MB 配置见 DTB `dma_reserved` 节点
- 视频流业务（VI/VENC 大 buffer）走 ion，used 大是**正常的**——判断异常看趋势（持续涨不回落 = 泄漏嫌疑）

## [HEAP] / [POOL] / [LARGE] 三段（内核堆与 app 堆同构）

| 段 | 含义 | 进 used_size？ |
|----|------|---------------|
| [HEAP] | TLF 堆（小中块 + extend 扩展区） | ✅（4.4 / dumpsys mm 的 Used 就是它） |
| [POOL] | mblk 定长池（fix_pool，按 BlkSize 分档） | ❌ 另算 |
| [LARGE] | k_mm_large_malloc 整页大块（> EXTEND_SIZE） | ❌ 另算（走 phymm/vmm 整页） |

app 侧对应 `dumpsys large_mm [阈值]`（带回溯）。

## post_load 段是什么（链接期静态定义，非运行时申请）

`meminfo 3.1 post_load image` 对应的内存由**链接脚本静态分配**，不是 `malloc`/`ion_alloc`。

**定义位置**：`vendor/anyka/board/sky3918av130-mk/link.ld.S`

```ld
__pre_load_end = .;
. = ALIGN(0x1000);
__post_load_start = .;              /* 紧跟 pre_load，4KB 对齐 */

.post_load_level0_driver_entry : {...}   /* 驱动入口表（按优先级分 3 级）*/
.post_load_level1_driver_entry : {...}
.post_load_level2_driver_entry : {...}
.post_text   : { *(.text .text.* .text*) }        /* 驱动代码 */
.post_rodata : { *(.rodata .rodata.*) }
.post_data ALIGN(0x1000) : { __post_data_start = .; *(.data .data.*) }
```

**哪些库会落进来**：pre_load 的 `.text` 用了 `EXCLUDE_FILE(POST_LIB)`，
而 `POST_LIB` 由 `POST_DRV_LIB` 宏列出（`link.ld.S:21`）：

```
libdrv_wlan_core · libdrv_wifi_* · libdrv_ethernet · libdrv_mmc · libdrv_rtc
libdrv_akfatfs · libdrv_pcm · libdrv_i2s* · libakfatmount · libdrv_usb
libdrv_uhc · libdrv_udc · usb · libakfat32fs · libdrv_motor · libdrv_crypto
libdrv_adckey · libdrv_gpiokey        + netdev · iobox · lwip
```

这些库的代码被排除出常驻段，全部落到 `.post_text` → 就是 `3.1` 的 2,008KB。

**配套的 `.post_pinned_text`**（`link.ld.S:672`，仅 `CONFIG_REMAP_SWAP==1` 时）：
把快启链（`libakv_encode` / `libdrv_venc` / `libdrv_venc_bridge`）钉住不驱逐，
注释写明「常驻=永久占池，不是不占池」——16M 内核池 832KB 里这段约 630KB。
它属于 xip 池（`3.6`），与 `3.1` 无重叠。

**报告口径**：`3.1` 是**链接期静态布局**，不是运行时申请 ⇒ 归「内核-静态」；
是否真占 DDR 见下方 `CONFIG_XIP_KERNEL` 判据。

## 静态 / 动态 判定依据（逐项溯源）

**判据**：这块内存**是不是运行时通过 `ion_alloc` / `malloc` 申请出来的**。
是 → 动态（业务停可释放）；链接期/启动期划定、运行期不归还 → 静态/预留。

| 项 | 类别 | 判定依据（代码/配置出处） |
|----|------|--------------------------|
| 多媒体保留区（ion 池） | **动态**（保留区口径） | `ion_alloc()` 运行时申请、`ion_free()` 可还；整块 reserve 计入 ReservedSz |
| post_load 代码映像 `3.1` | **静态/预留** | 链接脚本固定段；是否真占 DDR 看 `CONFIG_XIP_KERNEL` |
| post_load data/bss `3.2` | **静态** | `.data` + `.bss`(ZI)，链接期确定 |
| MMU 页表 `3.3` | **静态** | `__bss_start_all..__bss_start`，启动期建立 |
| 代码分页池 `3.6` | **静态/预留** | DTB `xip_reserved`；app 侧代码按需分页的 RAM 池 |
| 内核静态堆容量 `3.7` | **静态/预留** | `KERNEL_STATIC_HEAP_LEN`，链接期预留的池容量 |
| 内核堆 extend（ExHeap `4.1`） | **动态** | `k_mm_extend()` 运行时向 phymm 申请 |
| 内核 DMA 堆 `4.2` | **动态** | 驱动运行时申请 |
| 应用 data/bss `5.1` | **静态** | user.elf 加载后映射，不释放 |
| 应用堆 `5.3` | **动态** | malloc / `k_mm_large_malloc` |

### 三个关键认知（实测踩过坑）

1. **ion 没有"静态内存"** —— ion 是运行时分配器，池里只有 `ion_alloc` 拿走的才算占用。
   `reserve`（如 5,972KB）只是**池容量**，不等于占用。
   ❌ 错误：把 reserve 当静态 → 和 `meminfo used` 对不上。
2. **内核静态堆的"容量"不是"使用"** —— `KERNEL_STATIC_HEAP_LEN = 1MB` 是链接期预留的池，
   堆里实际 malloc 出去的（`kfree` 的 UsedSize）才是动态占用。
   ❌ 错误：把 1MB 整块算动态 → 重复计（extend 又算一次）。
3. **`ReservedSz` = ion 池 + 内核自身** —— 除 ion 外的 ReservedSz 全部归「内核-静态」。
   这是账本能同时闭合和体现静动的关键。

### 归并公式（报告主表）

```
多媒体保留区(ion) = meminfo 3.4 reserve
内核-静态         = meminfo 3.8 − ion     ← 3.1 + 3.2 + 3.3 + 3.6 + 3.7
内核-动态         = phymm KERNEL SumSize  ← ExHeap(extend) + DMA
应用-静态         = meminfo 5.1 (data + bss)
应用-动态         = meminfo 5.3 (app 堆，含 [LARGE])
空闲             = phymm TotalSize − UsedSize
```

### 四项校验（全过才算对）

```
① 已用小计 == meminfo 2.used
② 已用 + 空闲 == phymm TotalSize
③ ion + 内核静态 == phymm ReservedSz
④ 内核动态 == phymm KERNEL SumSize
```

实测（RTSP 单目 720p，DDR16M）：

```
ion 5,972 + 内核静态 4,376 = 10,348 == ReservedSz ✅
内核动态 476 == phymm KERNEL Sum ✅
已用 13,128 == meminfo 2.used ✅
已用 13,128 + 空闲 3,024 = 16,152 == phymm TotalSize ✅
```


## 历史峰值字段速查（判断余量够不够的核心）

**峰值 = 上电以来的历史极值**（只增不减，reset 清零）。判断「最坏时刻还剩多少」必须看它，不能只看当前值。

| 峰值 | 命令输出字段 | 源码变量 | 含义 |
|------|-------------|---------|------|
| 物理峰值占用 | `phymm` 的 **MaxUsedSz** 列 | `phymm_info.used_max`（`k_phymm.c:46`） | 物理池已分配的历史最高，**最直接的 OOM 判据** |
| 历史最低空闲 | `free` 的 **MinFree** 列 | `info.total − info.maxused`（`u_mm_debug.c:1115`） | 峰值时刻的剩余空闲，即「最坏余量」 |
| 内核堆峰值 | `kfree` 的 **MaxAllocSize** 列 / `meminfo 4.4` 的 `peak N` | `g_kmm_head->maxused_size` | 内核 TLF 堆历史最高 used |
| app 堆物理峰值 | `meminfo` 的 `peak (phys)` 行 | static-heap(已映射) + extend_total + large_max | app 堆峰值的物理口径分解 |
| 内核 DMA 峰值 | `meminfo 4.2` 的 `peak N` | dma head maxused | DMA 堆历史最高 |
| 单块最大分配 | `kfree` 的 MaxAllocSize、`dumpsys mm` 的 MaxFreeBlkSz | — | 最大连续块 / 最大单次分配 |
| **ion 峰值** | **无** | — | **无内建计数器**，须多时点采样取最大 |

### 用法要点

1. **报告必须并列当前值与峰值**：只报当前值会误判余量（业务刚起时看着很宽松，峰值可能早贴到上限）
2. **MinFree 与 MaxUsedSz 是同一时刻的两面**：`MinFree = Total − MaxUsedSz`，两者应自洽（可用作交叉校验）
3. **peak 与 used 差值 = 当前距最坏情况还有多少缓冲**：差值小说明业务一波动就可能触顶
4. **ion 峰值需人工采样**：在启动 / 取流 / 录像 / 全功能各阶段执行 `ion_dump`，取 `used` 最大值；报告中标注【采样值，非精确历史极值】
5. `maxused_size` 是**逻辑峰值**（含未写入的 malloc），与物理口径的 `peak (phys)` 有差异，标注清楚用的哪个

## 按任务 / 按调用点定位大头

- **内核堆按任务**：`kdumpsys mm` 尾部 `task allocation statistic`（HeapAllocSize 降序）
- **泄漏嫌疑行**：`Allocated in ISR N`（ISR 里分配无任务归属）、`Allocated by deleted task N`（任务删了内存没释放）
- **内核堆按调用点**：`kdumpsys mm_info` / `kdumpsys trace N`（>N 字节块，块头带 trace PC 链），PC 用**内核** elf 回解
- **app 堆按调用点**：`dumpsys mm_info` / `dumpsys trace N` / `dumpsys large_mm`，PC 用 app elf（user.strip.elf）回解
- **ion 按调用点**：`ion_dump`（先 `-t on` 开调用栈记录），caller PC 回解同上
- mm_site TOTAL（含块头）≈ kfree [HEAP] UsedSize，差 = MMLIST_HEAD_SIZE × 块数（几 KB）

## 配置开关对内存数字的影响（workbench/config.mk）

| 开关 | 影响 |
|------|------|
| `CONFIG_DDR_16M/32M` | DDR 容量变体：phymm TotalSize、ion reserve、内核堆布局都变 |
| `CONFIG_XIP` | 开时 post_load 代码走 xip 池按需换页（3.1=0、3.6>0）；关时 3.1=全量常驻 |
| `CONFIG_DTB_RELEASE` | 开时启动后释放 DTB 128KB（3.5=0 补注 [released]） |
| `CONFIG_REENT_SMALL` | newlib 每任务 _reent 1064B→96B，任务多时省显著堆 |
| `CONFIG_STACK_TRIM` | 内核栈/任务栈裁剪（−4KB 级） |
| `CONFIG_KERNEL_POST_LOAD` | 内核分段加载（保留区结构变化） |

对比不同配置的内存数字时，先确认这些开关一致，否则差异可能来自配置而非代码改动。
