# 命令输出格式逐字段解析

> 所有样例均为 2026-11-23 在 av130 工程（`av130_PDKV1.02_newest`，固件 `AOS 3.4.3`，板子 `EVB_CBDM_AK3918AV130N_ONE_I2C_DUAL`）通过串口 MCP 实抓，未经改写。
> 数字列宽在不同版本/不同构建下可能相差 0~2 个空格，**按列语义取数，不要按固定列下标截字符串**。

---

## 1. `phymm` —— 物理内存总账（唯一能看全局的命令）

```
-----------------Physical Memory Statistics---------------
[PHYMM]  | TotalSize | UsedSize  | FreeSize  | MaxUsedSz |
             61562880|   38862848|   22700032|   38862848|
----------------------------------------------------------
[DETAIL] | SharedSize| ReservedSz|
                    0|   37945344|
----------------------------------------------------------
[DETAIL] | SumSize   | StaticSize| ExHeapSize| DMASize   |
KERNEL              0|          /|          0|          0|
APP1           917504|     917504|          0|          0|
----------------------------------------------------------
```

字段含义（源码：`k_phymm.c: k_phymm_statis_show`）：

| 字段 | 含义 | 泄漏分析怎么用 |
|---|---|---|
| `[PHYMM] TotalSize` | 物理内存总量（DTB `/memory` 节点） | 分母 |
| `UsedSize` | `reserved + shared + Σused_detail[]` | **涨了才有意义，涨了先看下面三行** |
| `FreeSize` | `total - used_all` | 逼近 0 → 快要 OOM |
| `MaxUsedSz` | 历史峰值 | 峰值高但当前低 ≠ 泄漏 |
| `SharedSize` | `VMM_TYPE_MAP_SHARED` 占用 | 只增不减 → 共享内存未 unmap，去 `kdumpsys shm_info` |
| `ReservedSz` | `/reserved-memory` 预留区（DTB/镜像/媒体 ion） | **固定值，永远不释放，不算泄漏**。av130 实测 37945344 ≈ 36.2MB |
| `KERNEL` 行 | pid 0，`StaticSize` 恒为 `/`（镜像由 reserve 统计） | `ExHeapSize` 涨 = 内核堆扩展涨 |
| `APPn` 行 | 各应用进程；`StaticSize`=镜像、`ExHeapSize`=堆、`DMASize`=DMA | **`ExHeapSize` 涨就是该进程堆泄漏；`DMASize` 涨是媒体缓冲** |

**注意**：只有 `sum != 0` 的 APP 行才打印。APP1 就是第一个用户进程。

**判读示例**：上面这份 `KERNEL` 全 0 / `APP1` 只有 `StaticSize 917504`，说明当时只有 app 镜像在占、堆和 DMA 都还没起来 —— 属业务未启动状态。

---

## 2. `free` / `free -d` / `free -k` / `free -m`

```
(ash:/)# free -d
      TotalSize    UsedSize    FreeSize
phymm    61562880    38895616    22667264
heap      1048576      112192      936384

(ash:/)# free -k
      TotalSize    UsedSize    FreeSize     MinFree
Mem:        60120       37085       23034       22120
```

| 形式 | 含义 |
|---|---|
| `free` | 一行 `Mem:`，**单位字节**，`TotalSize` 是 phymm 总量 |
| `free -k` / `-m` | 同上但换算 KB / MB |
| `free -d` | **分两行**：`phymm`（物理）和 `heap`（当前堆，此处指 app 私有堆 `g_kmm_head`） |

字段定义（源码 `u_mm_debug.c: free_cmd`）：
- `UsedSize = phymm.used - 堆空闲`（即把堆里空闲的算成"没用"）
- `FreeSize = total - used + 堆空闲`
- `MinFree = total - phymm.maxused`

**关键**：`free -d` 的 `heap` 行是**当前提示符所在那一侧**的堆。要同时看内核和用户，必须分别跑 `kdumpsys mm` 和 `dumpsys mm`。

---

## 3. `kdumpsys mm` —— 内核堆概览 + **按任务统计（独有）**

```
-------------------------------[kernel] heap size overview --------------------------------
--- [kmm] -----------------------------------------------------------------
[HEAP]| TotalSz    | FreeSz     | UsedSz     | MaxUsedSz  | MaxFreeBlkSz  |
      |    1048576 |     564712 |     483864 |     484936 |     555616    |
[POOL]| PoolSz     | FreeSz     | UsedSz     | MinFreeSz  | MaxFreeBlkSz  |
      |      65536 |      36232 |      29304 |      36060 |         64    |
---------------------------------------------------------------------------
[POOL]| BlkSize    | UsedSize   | FreeSize   | MaxUsedSz  | AllocFail  |
      | 4          | 488        | 4          | 492        | 0          |
      | 8          | 496        | 8          | 504        | 0          |
      | 16         | 4576       | 32         | 4608       | 0          |
      | 32         | 7360       | 64         | 7424       | 0          |
      | 64         | 16384      | 64         | 16448      | 0          |
Total |            | 29304      | 172        | 29476      | 0          |
Pool Size 65536, Free Slice size 32768.
---------------------------------------------------------------------------
--------------------------- task allocation statistic -----------------------------
TaskName                 Prio  StackSize  HeapAllocSize
aos_init                 30    1536       302856
aos_ulog                 120   1536       81920
aos_mmcsd_detect         30    1024       912
aos_cli_uart             4     3072       1040
aos_app                  20    1024       16032
Allocated in ISR 0, Allocated by deleted task 0
-----------------------------------------------------------------------------------
```

### 3.1 `[HEAP]` 概览
| 列 | 含义 |
|---|---|
| `TotalSz` | 当前所有 region 之和 = `free_size + used_size`。**会随堆扩展增长**（每扩一次 +1MB） |
| `FreeSz` / `UsedSz` | 当前空闲 / 已用 |
| `MaxUsedSz` | 历史峰值 |
| `MaxFreeBlkSz` | 最大连续空闲块。**远小于 FreeSz = 碎片化**（见 pitfalls #5） |

### 3.2 `[POOL]` 固定块池（小块专用）
- `PoolSz` 固定 65536（`RHINO_CONFIG_MM_TLF_BLK_SIZE`），4 个 1KB slice 组成。
- 下面的分桶表按 2 的幂列出每种块大小的 Used/Free/MaxUsed/AllocFail。
- **POOL 里的块没有调用栈**（`krhino_owner_attach` 对 fix_pool 直接 return），所以 **POOL UsedSz 涨了无法直接定位**——这是最麻烦的情况，只能靠缩小业务范围或改代码加日志。

### 3.3 任务统计（**仅内核有**）
- `HeapAllocSize` = 该任务分配的堆块字节总和（按块头 `owner_id` 归集）。
- 统计口径：只算**染色正确的已使用块**；`owner_id == 0` 归到"ISR"，`owner_id` 对应任务已被删除归到"deleted task"。
- **`owner_id` 是 8 位**，任务数超过 255 会截断（见 pitfalls #4）。
- 用户态 `dumpsys mm` **没有**这一段（user 侧 `debug_task_find_by_id` 是空实现，永远返回 NULL）。

**用法**：`aos_init / aos_ulog / aos_app` 这些名字一眼能看出是哪个子系统吃内存。若某任务的 `HeapAllocSize` 在两次采样间持续增长，就是它。

---

## 4. `dumpsys mm` —— 用户堆概览

```
----------------------- [AOS app] heap overview -----------------------
--- [kmm] -----------------------------------------------------------
[HEAP]| TotalSz   | FreeSz    | UsedSz    | MaxUsedSz | MaxFreeBlkSz |
      | 1048576   | 936384    | 112192    | 112192    | 936384       |
[POOL]| PoolSz    | FreeSz    | UsedSz    | MinFreeSz | MaxFreeBlkSz |
      | 65536     | 63376     | 2160      | 63312     | 32           |
---------------------------------------------------------------------------
[POOL]| BlkSize    | UsedSize   | FreeSize   | MaxUsedSz  | AllocFail  |
      | 16         | 2096       | 32         | 2128       | 0          |
      | 32         | 64         | 32         | 96         | 0          |
Total |            | 2160       | 64         | 2224       | 0          |
Pool Size 65536, Free Slice size 61440.
---------------------------------------------------------------------------
```

与 `kdumpsys mm` 的区别：
1. **标题不同**：`[AOS app]` vs `[kernel]`，这是分辨两侧的直接依据
2. **没有任务统计段**
3. 堆头是 app 私有的 `g_kmm_head`（在 user.elf 里，IVA 0x10360000）
4. 数字列宽略有不同（`%-9d` vs `%11d`），别按列截取

---

## 5. `dumpsys mm_info` —— 用户态全部块

```
=========================== [AOS app] memory info ===========================
--- [kmm] all blocks (g_kmm_head=0x10360000) ---
ALL BLOCKS
Blk_Addr    Stat     Len  Chk      Caller    Point
0x103600e0  used       8   OK  0x0         (0x0 <- 0x0 <- 0x0 <- 0x0 <- 0x0 <- 0x0 <- 0x0 <- 0x0)
0x10360118  used   65944   OK  0x0         (0x0 <- 0x0 <- 0x0 <- 0x0 <- 0x0 <- 0x0 <- 0x0 <- 0x0)
0x103702e0  used    1120   OK  0x101be8ec  (0x101be8e8 <- 0x10000290 <- 0x10079a5c <- 0x10000200 <- 0x0 <- 0x0 <- 0x0 <- 0x0)
0x10370770  used    4192   OK  0x101be8ec  (0x101be8e8 <- 0x10000290 <- 0x100000c4 <- 0x10000210 <- 0x0 <- 0x0 <- 0x0 <- 0x0)
0x10371800  used    2144   OK  0x101be8ec  (0x101be8e8 <- 0x10000290 <- 0x1007b914 <- 0x10000224 <- 0x0 <- 0x0 <- 0x0 <- 0x0)
0x10372090  used    4192   OK  0x101be8ec  (0x101be8e8 <- 0x10000290 <- 0x10000174 <- 0x10000234 <- 0x0 <- 0x0 <- 0x0 <- 0x0)
0x10373120  used    1024   OK  0x101be830  (0x101be82c <- 0x101ced68 <- 0x101cc3c0 <- 0x101bf500 <- 0x1005bc64 <- 0x10000248 <- 0x0 <- 0x0)
0x10373550  used   32864   OK  0x101be8ec  (0x101be8e8 <- 0x10000290 <- 0x100784fc <- 0x1007858c <- 0x0 <- 0x0 <- 0x0 <- 0x0)
0x1037b5e0  free  936384   OK  0x0
0x1045ffd0  used   SENTL   OK  0x0
-- [kmm] free blocks --
freelist bitmap: 0x4000
   Address  Stat     Len  Chk    Caller
0x1037b5e0  free  936384   OK  0x0
-- [kmm] statistic --
[2^06] bytes:     0   |[2^07] bytes:     0   |...
[2^11] bytes:     2   |[2^12] bytes:     1   |[2^13] bytes:     2   |
[2^16] bytes:     7   |[2^17] bytes:     1   |...
=========================== heap overview ===========================
（同 dumpsys mm 的 HEAP/POOL 表）
```

### 5.1 块行的三组关键信息

| 段 | 位置 | 用法 |
|---|---|---|
| 块地址 | 行首 `0x10xxxxxx` | 用户 IVA，与 `_app_heap_start`(0x10352000 起) 对照，确认 elf 匹配 |
| `Stat` | 第 2 列 | `used` 参与统计；`free` 是空闲；`SENTL` 是哨兵 |
| `Len` | 第 3 列 | **用户数据大小（不含块头）**；`SENTL` 表示 `buf_size==0` |
| `Chk` | 第 4 列 | `OK` 正常；`!` 或数字 = 染色异常（损坏） |
| `Caller` | 第 5 列 | **分配者返回地址，泄漏定位的核心** |
| 回溯 | 括号内 | 8 层，仅当 `Len > trace_threshold` 时打印 |

### 5.2 全部 `free` 块段 & 统计段
- `-- [kmm] free blocks --` 列出空闲链表（按大小分级），用于看**空闲块分布是否碎片化**。
- `-- [kmm] statistic --` 是 `alloc_times[]`：按 2^N 桶的**历史分配次数**（累计，不随 free 减少）。可看出业务主要分配哪种大小。

### 5.3 `SENTL` 的含义
`0x1045ffd0  used   SENTL   OK  0x0` 是每个 region 的尾部哨兵（`buf_size = 0`），**遍历遇到它就意味着 region 结束**。它不是泄漏，行数是 region 数（通常 1~2 行）。

---

## 6. `kdumpsys mm_info` —— 内核全部块

结构与用户态完全一致，差异：
1. banner：`=========================== kernel memory info ===========================`
2. 堆头 `g_kmm_head` 在 `0x804xxxxx`（内核 PA 区）
3. **行数多得多**（av130 实测约 344 行），因为内核堆里块多
4. 回溯里**会出现 `0x8016xxxx` 这类解析不出符号的地址**（栈扫描误判），忽略

### 典型内核块样例（addr2line 已解析）

```
0x8045a2e0  used      88   OK  0x80012c70  (0x80012c6c <- 0x8000b2d8 <- 0x8000f1ec <- 0x80002264 <- ...)
0x8045b810  used   65536   OK  0x800549dc  (0x800549d8 <- 0x80054274 <- 0x80054994 <- 0x8000226c <- ...)
```
- `0x80012c70` → `sys_debug_print_stub debug_ksyscall.c:98`
- `0x800549dc` → `vfs_write vfs.c:725`

**注意 65536 字节的块**：`RHINO_CONFIG_MM_TLF_BLK_SIZE` 正好 65536，这是 `fix_pool`（POOL）的初始化块，属常驻开销，不是泄漏。

---

## 7. `dumpsys trace <N>` / `kdumpsys trace <N>`

同样输出 mm_info 全量，但**对每个 `Len > N` 的已分配块附 8 层回溯栈**。

```
Memory trace threshold set to 4096 bytes
dumpsys_mm_info_func start
...
0x10370770  used    4192   OK  0x101be8ec  (0x101be8e8 <- 0x10000290 <- 0x100000c4 <- 0x10000210 <- 0x0 <- ...)
0x103702e0  used    1120   OK  0x101be8ec                    ← 未超阈值，无栈
```

- 阈值是**"大于"**，`Len == N` 的块不打印栈。
- **建议阈值先设大**（如 4096/8192）减少输出量，确认热点后再降。
- 回溯栈里的 `0x0` 表示该层没有更多调用者，不是错误。

---

## 8. `dumpsys large_mm [阈值]` —— ≥1MB 大块（仅用户态）

```
============== Large Memory Statistics [User] ==============
[SUMMARY] TotalSize: 0, MaxSize: 0, CurCount: 0, FailCount: 0, Overflow: 0
-------------------------------------------------------------------------
No large memory allocations recorded.
=========================================================================
```

有记录时：
```
[RECORDS] (threshold: 0 bytes)
Idx | Address     | Size       | ActualSize | PID  | K/U | CallStack
----|-------------|------------|------------|------|-----|------------------
  0 | 0x10390000  | 2097152    | 2101248    |    1 |  U  | 0x1005bc64 0x10000248 ...
```

字段：
| 字段 | 含义 |
|---|---|
| `TotalSize` | 当前存活大块字节总和 |
| `MaxSize` | 历史峰值 |
| `CurCount` | 当前存活大块数 → **持续上涨就是大块泄漏** |
| `FailCount` | 大块分配失败次数（碎片/不足） |
| `Overflow` | **记录表（32 槽）溢出次数**，非 0 说明统计不完整 |
| `PID` | 分配者任务 ID（用户态是 `debug_task_id_now`） |
| `K/U` | K=内核分配，U=用户分配 |
| `CallStack` | 用户态回溯（来自 `ubacktrace_dump`） |

**重要**：内核侧**没有**暴露 CLI 入口（`k_large_mm_dump` 只在 `k_mm_trace.c` 里，被 uspace 的 `dumpsys large_mm` 通过 syscall 调用，且该命令固定 `K_MM_FILTER_USER`）。**要看内核大块，只能从 `phymm` 的 KERNEL ExHeapSize 间接判断，或 `kdumpsys mm` 里找 `prev = 0xFFFFFFFF` 标记的块。**

---

## 9. `kmmlk` / `mmlk` —— 泄漏打标（差分法核心）

```
(ash:/)# kmmlk
memory leak check start.
Add tag 1 when malloc
-----------------All new alloced blocks:----------------
Blk_Addr    Stat     Len  Chk      Caller    Point
--------------New alloced blocks info ends.-------------

(ash:/)# kmmlk 1
-----------------All new alloced blocks:----------------
Blk_Addr    Stat     Len  Chk      Caller    Point
0x8049f998  used    1040   OK  0x80021770  (0x8002176c <- 0x80021cfc <- 0x0 <- ...)
--------------New alloced blocks info ends.-------------
```

行为（源码 `cli_dumpsys.c: mem_leak` / `u_mm_debug.c: mem_leak`）：
- **无参调用**：`call_cnt++`，把新 tag 写入全局 `g_mmlk_cnt`，之后所有新分配的块 `trace_id = 新 tag`。
- **带参调用 `kmmlk N`**：列出 `trace_id == N` 且仍存在的块（即"打标 N 之后分配、至今没释放"）。
- `kmmlk 0` 非法（`care_cnt == 0` 直接返回空）——**tag 0 是"未打标"的初始值**，查不到。
- 上限检查：`query_index > call_cnt` 时会把查询索引置 -1（等于重新打标），别乱传大数。

**正确用法**：
```bash
kmmlk            # 打标 1
<跑一轮业务>
kmmlk 1          # 查泄漏
```
- 只查 `g_kmm_head`（**内核**）；`mmlk` 查用户堆。两个 `g_mmlk_cnt` 是**不同变量**，互不相干。
- 计数器是 **`uint8_t`**，256 次打标后回绕（pitfalls #2）。
- 打标后**所有**新分配都带 tag，包括临时对象 → **必须在业务完全跑完（临时对象已释放）后查**，否则混入正常峰值。

---

## 10. `kmmc` / `mmc` —— 染色完整性检查（损坏检测）

```
(ash:/)# kmmc
-----------------All error blocks:----------------

(ash:/)# mmc
dumpsys_mm_header_check start
-----------------All error blocks:----------------
```

- **无输出 = 全部染色正常**（这是好消息，说明没有越界写）。
- **有 `0x....` 输出 = 该块染色异常**，说明块头被覆写（UAF/越界写）。
- 这是**损坏检测**，不是泄漏检测。染色的定义：已使用块 `MM_DYE_USED=0xFEFE`，空闲块 `MM_DYE_FREE=0xABAB`。

---

## 11. `kdumpsys shm_info` —— 共享内存

```
shared mem info:
  addr          = 0x100000
  total_size    = 261120KB
  free_size     = 224256KB
  free_size_min = 224256KB
  free block- address 0x2500000~0x10000000 / size 0xDB00000(224256KB)
vaddr 0x00100000, paddr 0x81c00000, len 0x2400000, type 0x20, appmapbit 0x1
```

- 先打印共享 VA 空间（`k_space_show`）：总量/空闲/最小空闲/各空闲块。
- 再逐条列出映射：`vaddr / paddr / len / type / appmapbit`。
- **判据**：映射条目**只增不减** = 共享内存只映射不释放（会导致 `phymm` 的 SharedSize 涨）。
- av130 上 `paddr 0x81c00000, len 0x2400000`（36MB）= DTB `/reserved-memory` 里的媒体预留区映射。

---

## 12. `pgtbl` —— 页表（VMM 映射泄漏调查）

```
pgtbl [-p pid] [-v] [-s start] [-e end] [-o file]
```
- `-p <pid>`：看该进程页表（0 = 内核）
- `-s/-e`：只 dump 某地址区间（**必用**，全表输出极长）
- `-v`：不折叠相同项
- `-o /tmp/pgtbl.txt`：输出到文件（避免刷屏）

**典型用法**（怀疑某地址只有映射没有物理页/反了）：
```bash
pgtbl -p 1 -s 0x10300000 -e 0x10400000
```
输出形如 `[0x0004] level2 ptr, v[0x10300000,0x10400000) value:0x... addr:0x...`。

**判据**：`pgtbl` 里有映射、但 `phymm` 对应项不降 → 物理页仍被占；两者都涨 → VMM 映射泄漏。

---

## 13. 其他有用命令

| 命令 | 用途 |
|---|---|
| `watch -t 10 -n 2 free -d` | 每 2s 采样 10 次 `free -d`，看趋势（`-t` 次数 `-n` 秒数，Ctrl+C 中断） |
| `ps` | 任务表（Name/TID/PID/State/Pri/KStack/KFree/UStack/UFree） |
| `ps -L` | 进程组（PID/NAME/TASKS_CNT） |
| `debug` | Heap+Task+Queue+Sem 概览（比 `kdumpsys mm` 多队列信息） |
| `top` | 任务 CPU 占用 |
| `devmem <addr> <32/16/8>` | 读物理地址（可用于读块头验证） |
| `uptime` | 系统运行时长（配合内存曲线看是否随时间涨） |

**`watch` 是持续采样的首选**，输出不会被提示符截断：
```
watch -t 20 -n 2 free -d
Will monitor cmd free -d for 20 times with duration 2000 ms
```
