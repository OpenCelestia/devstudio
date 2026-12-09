# 已核实的坑（每一条都有代码位置或实测依据）

> 做判断前必读。这些坑都踩过或从源码确认过，按"会直接导致错误结论"排序。

> **验证方式**：2026-11-23 在 av130 上注入可控泄漏（`leaktest` 模块，每轮固定 8×1KB + 1×1MB + 1×strdup）做 ground-truth 验证，
> 下表带 🧪 标记的条目是该次实测直接确认的。

---

## #1 `Chk` 列异常 ≠ 泄漏（是内存损坏，会误导方向）

**现象**：`dumpsys mm_info` / `kdumpsys mm_info` 里某块 `Chk` 显示 `!` 或一个数字（不是 `OK`）。

**含义**：
- 已使用块应染色 `MM_DYE_USED = 0xFEFE`
- 空闲块应染色 `MM_DYE_FREE = 0xABAB`
- 不匹配 = 块头被别的数据覆写了 = **越界写 / UAF / double free**

**源码**：`k_mm.h:37-38` 定义染色值，`print_block()` 中 `b->dye != MM_DYE_USED` 时打 `!`。

**为什么危险**：覆写后的 `buf_size` 也乱了，块链遍历可能把同一块算两次/漏算，导致 `UsedSz` 虚高——**看起来像泄漏，实际是损坏**。

**正确做法**：先跑 `kmmc` / `mmc` 确认。有输出就先修损坏（找越界写的代码），不要继续分析泄漏。
用户态还有实时保护：`k_mm_free` 里 `dye == MM_DYE_FREE` 直接 `printk("WARNING, memory maybe double free!!")` 并 `umm_error()` 停机（`u_mm.c:666`）。看到这条日志就是 double free。

---

## #2 `kmmlk`/`mmlk` 的计数器只有 8 位，256 次后回绕

**源码**：`k_mm_debug.c:34` 与 `u_mm_debug.c:72` 均为 `uint8_t g_mmlk_cnt;`

**后果**：
- 打标 255 次后再打标，tag 回到 0
- **tag 0 是"未打标"的初始值**，`dump_kmm_chk(mmhead, 0)` 第一句就 `return`（`care_cnt == 0` 直接返回）
- 所以第 256 次打标之后，**再查 `kmmlk 0` 是查不到东西的**

**规避**：一次会话内打标不要超过一个手指数。用完可以 `reboot` 清零。

**另一个坑**：无参 `kmmlk` 会打印 `Add tag N when malloc`，但**如果此时有任务正在高频分配**，你看到的 N 和实际生效的 tag 可能有竞态。打标后用返回值核对。

---

## #3 POOL 里的块没有调用栈，涨了也定位不到代码

**源码**：`krhino_owner_attach()` 开头就有
```c
#if (RHINO_CONFIG_MM_BLK > 0)
    /* fix blk, do not support debug info */
    if (krhino_mblk_check(g_kmm_head->fix_pool, addr)) {
        return;              // ← 直接返回，trace/owner 都不写
    }
#endif
```
（`k_mm.c:899` 附近，用户态 `u_mm.c:932` 同款）

**后果**：所有走 `fix_pool`（≤64 字节，4 档：4/8/16/32/64）的分配，`Caller` 恒为 `0x0`、没有回溯。`[POOL] UsedSz` 涨了你**无法从 dump 定位**。

**判定是否 POOL 块**：块地址落在 POOL 区（`[POOL] PoolSz 65536`，紧邻 fix_pool 起始）。dump 里 `Caller = 0x0` 且 `Len ≤ 64` 的多半是。

**应对**：
1. 先看 `[HEAP] UsedSz` 是否也在涨——POOL 涨但 HEAP 不涨，说明泄漏在小对象
2. 缩小业务范围（关掉某个模块看是否还涨）
3. 实在要定位：临时在 `ak_malloc`/`malloc` 封装层加计数日志

**另外**：`krhino_mblk_info` 的 `MaxUsedSz` 列计算有个已存在的表达式（`(slice_cnt-1)*SLICE_SIZE + slice_offset`），是 slice 总量而非块大小，**别拿它当块尺寸**。

🧪 **实测确认（2026-11-23）**：注入 5 轮泄漏，每轮含 1 个 `strdup("aos-mem-leak-skill-selftest")`（26 字节）。结果：
- `ALL BLOCKS` 里**完全找不到**这些块（用户侧块的长度分布是 8/88/136/432/1024/1120/2144/4192/32864/65944，**没有任何 26~32 的块**）
- 只有 `[POOL] BlkSize=32` 桶的 `UsedSize` 从 64 → 160（+96 = 3×32）
- **结论：小对象泄漏在堆块链里是隐形的，只能从 POOL 汇总桶的差值推断存在，无法定位到调用点**

判据：若 `phymm` 和 `[HEAP] UsedSz` 都解释不了总量增长，再查 `[POOL]` 各桶的 `UsedSize` 是否单调涨。

---

## #4 `owner_id` 只有 8 位，任务数超 255 会截断

**源码**：`k_mm.h:89` `uint8_t owner_id;`，赋值处 `k_mm.c:590/864`：`get_b->owner_id = (uint8_t)debug_task_id_now();`

**后果**：
- `task_id` 是 `uint32_t`（`k_task.h:73`，`k_task.c:150` 自增）
- 任务反复创建/删除超过 255 次后，`(uint8_t)id` 会碰撞
- `kdumpsys mm` 的 task allocation 统计会**归错任务**甚至归到错误的名字

**判据**：如果 task allocation 里出现"某低频任务吃了几百 KB"这种明显不合理的数据，怀疑截断。用 `ps` 看当前任务总数和 `task_id` 范围辅助判断。

**用户态更严重**：`debug_task_id_now()` 在 user 侧是**空实现**，固定返回 `0xa5a5`（`u_mm_debug.c:60`）。所以用户态所有块的 `owner_id` 都是 `(uint8_t)0xa5a5 = 0xa5`，**用户态没有按任务归集的能力**，这也是 `dumpsys mm` 没有任务统计段的原因。

---

## #5 `MaxFreeBlkSz` 远小于 `FreeSz` = 碎片化，不是泄漏

🧪 **反向坑（实测 2026-11-23，更危险）：`k_mm_shrink` 会让 Heap UsedSz 回落，掩盖真泄漏。**

注入 1MB 大块泄漏期间实测 `dumpsys mm`：
```
轮1 heap_used=217096
轮2 heap_used=284312   ← 小块进来
轮3 heap_used=251400   ← 收缩，回落了
轮4-7 heap_used=251400 ← 完全持平
```
只看堆会判"稳态/回落 → 非泄漏"。但同期 `phymm_used` 每轮 +1056768。

**原因**：单块释放 > `RHINO_CONFIG_MM_SHRINK_TSD`(128KB) 时会触发 `k_mm_shrink` 归还整块 region，
`UsedSz` 因此下降。**大块泄漏根本不进堆统计，小块泄漏又可能被收缩抵消。**

**铁律：判泄漏必须 `phymm_used` 与堆 `UsedSz` 双口径同时看，任一在涨就是泄漏。**

**现象**：
```
[HEAP]| TotalSz | FreeSz | UsedSz | MaxUsedSz | MaxFreeBlkSz |
      | 1048576 | 500000 | 548576 | 560000    | 8192         |
```
`FreeSz` 有 500KB，但最大连续块只有 8KB。

**含义**：内存没泄漏，但**碎片化严重**，大一点的分配（如 >8KB）会失败，表现为"明明有内存却 malloc 失败"。

**为什么要区分**：用户报"内存泄漏"，实际是碎片 → 修法完全不同（不是找 free 缺失，是调整分配模式/池化）。

**判据**：
- `FreeSz` 稳定但 `MaxFreeBlkSz` 持续下降 → 碎片
- `FreeSz` 持续下降 → 真泄漏

**相关**：`phymm` 的缺页预留池（`k_phymm_pf_pool`，128KB/4KB 粒度）就是为对抗碎片加的补丁（`k_phymm.c:55-68` 有详细注释）。

**触发条件参考**：`k_mm_shrink` 只在某个 region 的中间块完全空闲且尾部是哨兵时才回收整块（`u_mm_dyn.c:148`），所以**部分释放的 region 永远收不回**，这是碎片的结构性来源。

---

## #6 `dumpsys large_mm` 只有 32 个槽位，会溢出且不完整

**源码**：`k_default_config.h:131-133`
```c
#ifndef K_MM_LARGE_MALLOC_RECORD_MAX
#define K_MM_LARGE_MALLOC_RECORD_MAX        32
#endif
```
`k_large_mm_find_free_slot()` 线性找第一个空槽，找不到就 `record_overflow++` 并返回 -1（`k_mm_trace.c:218-224`）。

**后果**：
- 同时存活的大块超过 32 个时，后来的记录**不会进表**
- `Overflow` 字段非 0 = 统计已不可信
- `TotalSize/CurCount` 是**聚合值**（不受槽位数限制），仍然准确 → **优先看这两个**

**规避**：若 `Overflow > 0`，只信 `CurCount`/`TotalSize` 的趋势，别信 `RECORDS` 逐条列表的完整性。

**另外**：内核侧**没有** CLI 入口。`dumpsys large_mm` 是用户态命令（`u_mm_debug.c:734`），syscall 里固定传 `K_MM_FILTER_USER`。**想看内核大块只能用 `phymm` 的 KERNEL ExHeapSize 间接看。**

---

## #7 堆扩展是 1MB 粒度，单点对比必然误判

**源码**：`k_default_config.h:120-121` `RHINO_CONFIG_MM_EXTEND_SIZE = 0x100000`（1MB）

**后果**：`TotalSz` 不是单调平滑增长的，而是**在 1MB、2MB、3MB... 之间跳**。所以：
- 采一次 1048576、再采一次 2097152，**可能是正常的一次扩展，不是泄漏了 1MB**
- 必须看 `UsedSz`（不含扩展出来的空闲）而不是 `TotalSz`

**`TotalSz` 的正确读法**：`TotalSz = FreeSz + UsedSz`，它涨说明扩展过，但**不代表这些内存被用了**。判泄漏只看 `UsedSz`。

**另**：`k_mm_shrink` 在 free 后若 `free_buf_size > RHINO_CONFIG_MM_SHRINK_TSD`（=EXTEND_SIZE>>3 = 128KB）会尝试收缩（`k_mm.c:1028`）。所以**大块释放后 TotalSz 可能回落**，也别把回落当异常。

---

## #8 `free` 的 UsedSize 口径与其他命令不同

三套口径，容易对不上：

| 命令 | UsedSize 含义 |
|---|---|
| `phymm` | 物理已用（含 reserved + shared + 所有进程） |
| `free` | `phymm.used - 堆空闲`（把当前堆的空闲当"未用"扣掉） |
| `dumpsys mm` 的 `[HEAP] UsedSz` | **纯堆内已分配字节**（`g_kmm_head->used_size`） |

**所以**：`free` 报的 UsedSize 和 `dumpsys mm` 的 `[HEAP] UsedSz` **本来就不同**，差值是"其他堆的占用"。**跨命令比绝对值 = 必然得出错误结论**。

**正确做法**：**同一条命令前后对比**，不要跨命令。

---

## #9 elf 与固件不匹配 → 所有符号化结论作废

**核对方法**（必做）：
```bash
arm-none-eabi-nm user.elf | grep _app_heap_start
# 实测 av130 user.elf: 10352000
```
板子上 `dumpsys mm_info` 的块地址应在 `0x10352000 ~ 0x20000000`（app 的动态 VA 区间）。
- 地址对不上 → elf 不是板上跑的那个，**换成对应 app 的未 strip elf**
- 常见 app 的堆起始：`fr_demo` 0x10151000、`onvif_rtsp_demo_av130_svp2` 0x10231000、`test` 0x101aa000

**strip 的 elf 不能用**：
```bash
$ arm-none-eabi-addr2line -e user.strip.elf 0x100b6548
?? ??:0
```
`user.strip.elf` 的 `.symtab` 已被删，`nm` 返回 0 行。**必须用 `user.elf`**（未 strip，14MB+）。

**内核同理**：用 `workbench/workspace/image/aos.elf`（含 .symtab）。`aos.bin` 和 `burntool/aos.elf` 不确定含符号，优先用 image 下的。

---

## #10 内核回溯里的 `0x8016xxxx` 是垃圾地址

**实测**：内核回溯栈里常见 `0x8016cd24 <- 0x800349a0 <- ...`，其中 `0x8016cd24` 解析出 `?? ??:0`。

**原因**：`0x8016cd24` 落在 `.init`(0x80169700)/`.rodata`(0x80169710) 段内，不是代码。是 `backtraceFromStack` 栈扫描时把数据当成返回地址了。

**处理**：`addr2line` 返回 `??` 的直接丢弃，**不要**去 `objdump` 里找、也不要当成"未知函数"写进报告。

**判据**：正常代码地址都在 `.text`(0x80000000~0x8016xxxx 之前) 或用户 `.text`。**解析出 `??` 的项直接跳过。**

---

## #11 提示符会截断命令输出，必须用游标增量读取

**实测**：用 `dbg_send` 发 `dumpsys mm_info` 并 `expect: "ash:/"` 时，**只有 10 行输出**——因为命令回显里含 `(ash:/)# `，expect 立刻命中了。

**正确抓完整输出的方法**：
```python
# 1) 先取游标
cur = log_read {"max_lines":1} -> next_cursor
# 2) 发命令（expect 用宽松模式或不 expect）
dbg_send {"command": "...", "timeout": 5}
# 3) sleep 足够时间拿到完整输出
# 4) 按游标读增量
log_read {"since_cursor": cur, "max_lines": 3000}
```

`mm_info` 类命令输出可达 344 行（内核），**必须按游标读**，`dbg_send` 的 `captured` 会被截断。

---

## #12 连续采样不要用 log_grep，会捞到历史

同 `aos-media-triage` 的教训：`log_grep` 搜全缓冲区，会把**之前别人敲的命令**也搜出来，误以为是本次采集的。

**做"跑 N 轮看趋势"时**：每轮 `log_read {since_cursor}` 增量读，或直接用板子上的 `watch` 命令（见 `command-output.md` §13）。

---

## #13 `dumpsys mm_info` 里的 `Point` 列永远是 `0x0`

**源码**：`u_mm_debug.c:256` 表头写了 `Point`，但 `print_block()` 里**根本没有打印 Point 这个字段**——`Caller` 打完之后如果没到阈值就直接 `\r\n` 了。表头是历史遗留。

**所以**：`Point` 列不存在实体数据，**不要试图解析它**，也不要因为"Point 都是 0"而怀疑数据有问题。

---

## #14 `dumpsys trace` / `kdumpsys trace` 的阈值是"严格大于"

**源码**：
- 内核 `k_mm_debug.c:105`：`(b->buf_size > trace_threshold)` —— 注意这里比较的是 **`buf_size`（含状态位）**，不是 `MM_GET_BUF_SIZE(b)`
- 用户 `u_mm_debug.c:155`：`(MM_GET_BUF_SIZE(b) > trace_threshold)` —— 比较的是**纯 buf_size**

**后果**：内核版因为带了 `MM_BUFF_FREE`(bit0) 等状态位，同一个块在内核版可能比用户版"多 1~3 字节"，但实际影响可忽略。**两侧都是"大于"，传 512 时 512 字节的块不会打印栈。**

**建议**：想覆盖 512 就用 `trace 511` 或直接 `trace 256`。

---

## #15 先排"人为注入的测试代码"，再怀疑业务

**实测（2026-11-23，av130）**：用户报告 rtsp 业务跑一段时间后泄漏。真实原因是
`apps/rtsp/src/ak_rtsp_demo.c` 的 `change_fps_pthread` 里被注入了自测泄漏代码：

```c
ak_sleep_ms(100);
beginLeakTimes++;
if ((beginLeakTimes >= 1200) && (beginLeakTimes % 10000 == 0))
    leak_memory();        // 100ms × 10000 ≈ 16.7 分钟一跳，每跳 1MB+4096 + 8KB + strdup
```

**信号特征**（认一下，很快）：
- `phymm_used` 一次性 +`1056768`，正好 `1MB + 4096`
- `dumpsys large_mm 0` 的 `CurCount` 从 0 变 1，`Size=1052672`
- addr2line 出来是 `leak_memory` / `leak_one_round` 这类名字
- 块大小是整齐的 `1MB+4096` 而不是业务里的不规则帧缓冲大小

**确认三步**（比在业务代码里挖快得多）：
```bash
# ① 工程全局 grep，命中即可疑
grep -rn "LEAK_BIG_SIZE\|LEAK_SMALL_SIZE\|leak_memory\|skill-selftest\|leak_one_round" \
     --include="*.c" --include="*.h" . | grep -v "\.vscode-server"

# ② 是否当前工程独有（其余副本应为 0）
for f in ../*/apps/rtsp/src/ak_rtsp_demo.c; do echo "$(grep -c leak_memory $f) $f"; done

# ③ VSCode 本地历史确认编辑时间点（resource 字段 = 被改的文件）
cat ~/.vscode-server/data/User/History/*/entries.json | grep -o '"resource":"[^"]*<文件名>[^"]*"'
```

**另一个快速信号**：文件级 `malloc` 计数远大于 `free` 计数（实测 `ak_rtsp_demo.c malloc=6 free=0`），
一条 `grep -c` 就能筛出可疑文件，早于任何运行期采样。

**纪律**：grep 命中 + `large_mm` 命中 = 结论闭合，**立刻停**，不要再跑趋势采样。
本 skill 自己的验证流程会注入这类代码，跑完务必确认已删除。

---

## #16 后台采样脚本必须 `python3 -u`，不要接 `| tail`

**实测踩坑（2026-11-23）**：`python3 mm_trend.py ... | tail -40 &` 后台跑，stdout 被 `tail` 块缓冲
（管道下 Python 默认 8KB 块缓冲），进程在跑但输出文件一直是 **0 字节**，白等两轮共 7 分钟。

**正确写法**：
```bash
python3 -u /tmp/mm_trend.py ... > /tmp/trend.log 2>&1 &
# 或管道时显式关掉缓冲
python3 -u ... 2>&1 | tee /tmp/trend.log
```

**进度观测**：每轮输出后立刻 `tail /tmp/trend.log`，**若 2 轮后仍是空的，先怀疑缓冲，不要怀疑板子**。

**顺带**：一条采样命令的实际耗时 ≈ 各命令等待秒数之和（5 条命令约 45s），
标称 "8 轮 × 60s" 实际是 8 × (60+45) ≈ 14 分钟。报时间给用户时按实际值算，别按标称值。
