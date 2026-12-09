# 命令参考——逐命令输出格式解读（板证实测 2026-11-26，DDR16M 720p 配置）

## free —— 所有内存汇总（用户视角总览）

实现：`u_mm_debug.c::free_cmd`（uspace）。支持 `-k`（KB）/`-m`（MB）/`-d`（分层）。

```
(ash:/)#        TotalSize | UsedSize  | FreeSize  | MinFree   |
Mem:     16556032|   10855704|    5700328|    5693440|
LargeMalloc:      0|          0|          0|
```

- **TotalSize**：物理内存总量（= phymm TotalSize，此处 16556032 B ≈ 16168 KB）
- **UsedSize**：物理已映射 − app堆已映射未分配（口径见 reconciliation.md；**不是** phymm 的 used_all）
- **FreeSize** = Total − Used
- **MinFree**：历史最低空闲（水位告警判据）
- **LargeMalloc 行**：app 大块分配器（k_mm_large_malloc）存活字节/峰值等

`free -d` 分层：

```
(ash:/)#        TotalSize | UsedSize  | FreeSize  |
phymm    16556032|   10862592|    5693440|     ← 物理池（= phymm UsedSize 口径）
heap      1048576|      54872|     993704|     ← app 堆（g_kmm_head，逻辑）
large           0|          0|          0|     ← app 大块
```

注意 phymm 行 UsedSize（10862592）> free 主输出 UsedSize（10855704），差 10688 B = app 堆已映射未分配——这正是两个口径的差异实例。

## meminfo —— 所有内存（聚合分解，一次拿全量）

实现：`u_mm_debug.c::meminfo_cmd`（uspace，一次 `SYS_DEBUG_MEMINFO` syscall + app 自取堆数据）。

```
==================== Memory Info ====================
1. Resident (preload, outside pool)
   total 213 KB  text 203  rodata 0  data 9 KB
2. Physical Memory
   total     : 16168 KB  (phymm TotalSize)
   allocated : 10608 KB  (phymm UsedSize)
   used      : 10601 KB  (free UsedSize)
   free      : 5566 KB  (free FreeSize)
3. Kernel Reserved (ReservedSz = 10284 KB)
   3.1 post_load image   : 1936 KB  (text 1532  rodata 399  pad 3, in xip pool)
   3.2 post_load data    : 476 KB  (data 25  bss 448, pad 0.5K, symtab+pm 1.6K)
   3.3 mmu page table    : 108 KB  (L1 32  L2 pool 64  pad 12, L2 used 19 KB)
   3.4 ion region        : 5972 KB (reserve 5972 / actual 0)
   3.5 DTB region        : 0 KB (reserve 0 / actual 0)  [released 64KB]
   3.6 xip pool          : kern 0 KB  app 768 KB
   3.7 kernel init heap  : 1024 KB
   3.8 sum               : 10284 KB  (3.1+..+3.7)
4. Kernel Memory (KERNEL Sum = ExHeap+DMA = 0 KB)
   4.1 ExHeap      : 0 KB
   4.2 DMA         : 0 KB (heap used 0 / peak 0)
   4.3 HEAP total  : 1024 KB
   4.4 HEAP used   : 321 KB  (kfree, peak 422)
5. App Memory (App Sum = statics + HEAP phys used = 317 KB)
   5.1 statics 264 KB  : text 0 (368 in xip pool @3.5)  data 248  bss 16 KB
   5.2 HEAP total      : 1023 KB (static-heap 1023 + extend 0 + large 0)
   5.5 HEAP phys       : 60 KB (static-heap 60 + extend 0 + large 0)
   5.3 HEAP phys used  : 53 KB (static-heap 53 + extend 0 + large 0)
       peak (phys)     : 60 KB (static-heap 60 + extend 0 + large 0)
=====================================================
```

字段解读：
- **§1 Resident**：内核常驻段（pre_load，不走 phymm 池）。text 含 evict cluster 扣除（如 evict 回收会补注一行）
- **§2**：allocated = phymm used_all；used/free = free 命令同口径
- **§3 Reserved**：内核保留区逐项（3.1 post_load 镜像 remap 开时=0 但括号给真实大小；3.3 MMU 页表；3.4 ion reserve/actual；3.5 DTB 释放后=0 补注 [released]；3.6 xip 换页池；3.7 内核静态堆）
- **§4**：KERNEL Sum = ExHeap + DMA（内核镜像走 reserve 不进 used_detail，故无 image 列）；4.4 = kfree 的 [HEAP] UsedSize
- **§5**：App Sum = statics + HEAP phys used；5.1 remap 开时 app text 在 xip 池不计 statics；5.3 = 物理已用（静态堆钳到已映射页）；5.5 = 已映射物理；5.3 与 5.5 差 = 已映射未分配

## kfree —— 内核态内存汇总（内核堆三段）

实现：`debug_overview.c::debug_mm_summary`（经 uspace shell 暴露）。

```
[HEAP]| TotalSize     | FreeSize      | UsedSize      | MaxAllocSize  |
      |    1048576    |     735120    |     313456    |     617472    |
[POOL]| PoolSize      | FreeSize      | UsedSize      | MaxAllocSize  |
      |       8192    |       1076    |       7116    |         64    |
[LARGE]| TotalSize     | MaxSize       | CurBlkCnt     | FailCnt       |
      |          0    |          0    |          0    |          0    |
```

- **[HEAP]**：内核 TLF 堆 `g_kmm_head`（含 extend 扩展区；分配 ≤ RHINO_CONFIG_MM_EXTEND_SIZE 走此堆）。UsedSize = used_size（meminfo 4.4 同源）；MaxAllocSize 是历史峰值水位
- **[POOL]**：mblk 定长小块池（fix_pool），另算，不进 [HEAP]
- **[LARGE]**：k_mm_large_malloc 整页大块（> EXTEND_SIZE），不计入 [HEAP] used_size

## phymm —— 物理内存占用（owner 分解）

实现：`k_phymm.c::k_phymm_statis_show`（phymm_cmd）。

```
-----------------Physical Memory Statistics---------------
[PHYMM]  | TotalSize | UsedSize  | FreeSize  | MaxUsedSz |
             16556032|   10862592|    5693440|   10862592|
----------------------------------------------------------
[DETAIL] | SharedSize| ReservedSz|
                    0|   10530816|
----------------------------------------------------------
[DETAIL] | SumSize   | StaticSize| ExHeapSize| DMASize   |
KERNEL              0|          /|          0|          0|
APP1           331776|     331776|          0|          0|
```

- **[PHYMM]**：物理池总量/已用/空闲/历史峰值。UsedSize = used_all（**与 free 的 Used 不同口径**，差 app 堆已映射未分配）
- **ReservedSz**：内核保留区（ion reserve、post_load、页表、内核静态堆等；= meminfo 3.8 sum 同源）
- **KERNEL 行**：镜像列恒 `/`（内核镜像走 reserve 不进 used_detail）；ExHeap = 内核扩展堆占用 phymm 的量；DMA = g_dma_head 通道（ion-type=1 时恒 0，见坑）
- **APPn 行**：每个用户进程的 Static（段+bss demand 页）/ ExHeap（extend 扩展区）/ DMA 分解

## kdumpsys mm —— 内核态内存汇总（含按任务分配统计）

实现：`cli_dumpsys.c::dumpsys_cmd`（kdumpsys）→ `k_mm_debug.c`。

```
-------------------------------[kernel] heap size overview --------------------------------
--- [kmm] ---
[HEAP]| TotalSz    | FreeSz     | UsedSz     | MaxUsedSz  | MaxFreeBlkSz  |
      |    1048576 |     735120 |     313456 |     432968 |     617472    |
[POOL]| PoolSz     | FreeSz     | UsedSz     | MinFreeSz  | MaxFreeBlkSz  |
      |       8192 |       1076 |       7116 |       1068 |         64    |
[POOL]| BlkSize    | UsedSize   | FreeSize   | MaxUsedSz  | AllocFail  |
      | 4          | 524        | 0          | 524        | 0          |
      ...
--------------------------- task allocation statistic -----------------------------
TaskName                 Prio  StackSize  HeapAllocSize
aos_init                 30    1024       225984
aos_ulog                 120   3072       16640
aos_cli_uart             99    2048       1040
aos_app                  20    1024       20552
Allocated in ISR 0, Allocated by deleted task 0
```

- [HEAP]/[POOL] 与 kfree 同源（多 MaxFreeBlkSz 碎片指标）
- **task allocation statistic**：**内核堆按任务聚合**（定位内核堆大头的主工具）——HeapAllocSize 降序找大户；`Allocated in ISR`（ISR 分配，泄漏嫌疑）、`deleted task`（已删任务未释放，泄漏嫌疑）是泄漏排查关键行
- 子命令（`dumpsys_func` 分发）：`task`（任务表）/ `mm_info`（块级明细含 trace）/ `trace N`（>N 字节块）/ `mm`（概览，即上表）

## dumpsys mm —— 应用态内存汇总（app 堆）

实现：`u_mm_debug.c::dumpsys_cmd`（uspace）。

```
----------------------- [AOS app] heap overview -----------------------
--- [kmm] -----------------------------------------------------------
[HEAP]| TotalSz   | FreeSz    | UsedSz    | MaxUsedSz | MaxFreeBlkSz |
      | 1048576   | 993704    | 54872     | 54872     | 993704       |
[POOL]| PoolSz    | FreeSz    | UsedSz    | MinFreeSz | MaxFreeBlkSz |
      | 8192      | 6016      | 2176      | 5952      | 32           |
```

- 数据源是 **app 自己的 g_kmm_head**（uspace 堆），与 kfree 的内核堆是两个堆，不可混
- 子命令：`mm`（概览）/ `mm_info`（块级）/ `trace N`（>N 块）/ `large_mm [阈值]`（大块+回溯）

## ion_dump / ion_free —— 保留区内存统计（ion/DMA 池）

实现：`ak_ion_dev.c:764`（ion_dump）/ `apps/utils/cmd_ion.c`（ion_free）。

```
==================== ion dump ====================
heap anyka,dma-reserve id=1: total=5972KB used=0KB free=5972KB live=0(0KB)
 (no live allocation)
track mem: nodes=0 node=28B caller_data=0B cost=48B/alloc total~0B
=====================================================

    TotalSize | UsedSize  | FreeSize
Mem  06115328 | 00000000 | 06115328      ← ion_free（注：数值为十六进制显示）
```

- ion 是 DTB `reserved-memory` 的 `dma_reserved` 独立池（本板 5972 KB，DDR16M 配置），**不占 phymm**（ion-type=1）
- `used`/`live`：当前存活分配；有分配时逐笔列 vaddr/len/task/caller——caller 是 PC，用 `addr2line -e <app elf> -f <PC>` 回解（app 侧分配）；内核侧分配用内核 elf
- `ion_dump -t on`：打开 alloc 一级调用栈记录（默认关；开启有 48B/alloc 开销）
- `ion_free` 的行是 ion 堆剩余（used=0 表示全空闲）
- **DMA 视频流场景下 used 大是正常的**（VI/VENC buffer 走 ion）；used 持续增长不回落 → 泄漏嫌疑

## xip_stat —— remap/xip 换页池统计

实现：bengine（原 remap_stat，对外改称 xip）。

```
dload: faults=104 reloads=174 in_reload=0 last_fault_va=0x100871bc
+--------+-------+------+-----+------+------+---------+--------+----------+------+------+
| pool   | total | used | pin |  hot | free | swap_in |  evict | eval_rld | eval |
+--------+-------+------+-----+------+------+---------+--------+----------+------+------+
| app    |   192 |   93 |   8 |    0 |   99 |      93 |      0 |        0 |    0 |
+--------+-------+------+-----+------+------+---------+--------+----------+------+------+
```

- 单位是**页**（4KB）。remap/xip 开启（CONFIG_XIP=y）时 post_load 代码走此池按需换页
- `faults/reloads`：缺页换入次数（偏高说明工作集 > 池容量，会拖性能）
- `pool=app`：app 侧 remap 池；kern 行为内核侧（本配置未启用）
- meminfo 3.6 的 xip pool 总量（页×4KB）与此表 total 对应
