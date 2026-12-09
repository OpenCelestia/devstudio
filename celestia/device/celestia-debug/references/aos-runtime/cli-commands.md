# AOS CLI 调试命令详解（Sky39AV130 / armv5-mk）

> 源码位置对照，修改/扩展命令时按此索引：
> - 任务/内存命令：`os/kernel/kernel/core/cli_console/cli_dumpsys.c`
> - top/latency/watch：`cli_default_command.c` / `cli_top.c`
> - 概览 debug：`os/kernel/kernel/core/debug/debug_overview.c`
> - panic/lastword：`debug_panic.c` / `debug_lastword.c`
> - backtrace：`os/kernel/kernel/arch/arm/armv5-mk/common/k_backtrace.c`
> - 堆 debug：`os/kernel/kernel/core/rhino/k_mm_debug.c`

## 1. kdumpsys 子命令一览

入口 `kdumpsys`，带不同子参数：

| 子命令 | 条件 | 功能 |
|---|---|---|
| `kdumpsys task` | KOBJ_LIST | 任务表（等同旧 ps） |
| `kdumpsys mm_info` | MM_DEBUG | 逐块 dump 堆（含 POOL） |
| `kdumpsys mm_site` | MM_DEBUG | 按分配点聚合排行（有界输出） |
| `kdumpsys shm_info` | MM_DEBUG | 共享内存 map |
| `kdumpsys trace <sz>` | MM_DEBUG | 设阈值后 dump（只看 >sz 的分配） |
| `kdumpsys mm` | MM_DEBUG+MM_TLF | 两堆 overview 摘要 |
| `kdumpsys large_mm [sz]` | K_MM_LARGE_MALLOC_STATISTIC && TRACE | 大块分配排行+栈 |
| `kdumpsys info` | SYS_STATS | 系统统计信息 |

## 2. 任务状态枚举

`task_state`（k_obj.h）与输出串映射（cli_dumpsys / debug_overview）：

| 值 | 内核 | 说明 |
|---|---|---|
| 1 | RDY | 就绪（在就绪队列） |
| 2 | PEND | 阻塞等信号量/互斥/队列/event |
| 3 | SUS | 被 krhino_task_suspend 挂起 |
| 4 | PEND_SUS | 等待中被再挂起 |
| 5 | SLP | 睡眠 (krhino_task_sleep) |
| 6 | SLP_SUS | 睡眠中被挂起 |
| 7 | DELETED | 已删除/待回收 |

注意 0 是 ERROR/UNK。挂死分析中最常见卡点：**PEND（等资源）**、**SLP（自己睡眠
忘唤醒）**、**SUS（被永久挂起）**。

## 3. dumpsys task 输出逐列解读

```
Name  TID  PID  State  Prio  Policy  KStackSize KMinFreesize UStackSize UMinFreesize Runtime Candidate
```
- **TID**：内核任务 id（kmmlk 的 owner_id / stack_dump / taskbt 的入参）。
- **PID**：0=内核任务，非 0 为用户进程组（uspace）。
- **KStackSize / KMinFreesize**：内核栈总大小与历史最小剩余（字节）。
- **UStackSize / UMinFreesize**：用户栈（uspace 任务才有）。
- **Runtime**：累计运行时间（SYS_STATS，单位由系统时钟决定，用于横向比较占比）。
- **Candidate**：Y = 当前 CPU 将调度的任务。
- 多核版还会输出 cpu_binded/cpu_num/cur_exc。

任务名 >18 字符会被截断显示。

## 4. taskbt 输出与解析

```
========== Uspace Call stack ======     ← 用户态帧，用 user.elf 解析
backtrace : 0x80F7C260
...
========== Kernel Call stack ==========  ← 内核帧，用 aos.elf 解析
backtrace : 0x80051D10
...
backtrace : invalid lr                  ← LR 不可信/帧链断裂，停止
==========    End     ==========
```

解析（两种等价方式）：
```bash
# 方式 A：脚本批量（按段自动选 elf）
tools/parse_elf/parseElf.sh -k image/aos.elf -u image/user.elf -t bt.txt
# 方式 B：逐条
/opt/arm-aos-eabi-reentsmall/bin/arm-none-eabi-addr2line -pfiCe image/aos.elf 0x80051D10 0x8004E354
```

## 5. kmmlk 差分流程（重点）

```
kmmlk          → 打 tag1（打印 "Add tag 1 when malloc"），此后 malloc 的块 trace_id=1
kmmlk          → 再打 tag2 并列出 tag1 之后新分配未释放的块
kmmlk <n>      → 只查询第 n 个 tag 时的增量
```
输出：
```
Blk_Addr    Stat     Len  Chk      Caller    Point
0x8034a1b0  used     128  OK      0x800f1234  ...
```
- `Chk` 列非 OK = 块头校验异常。
- `Caller` = 分配点返回地址（addr2line 解析）。
- 判读：两次 tag 之间的业务流量应产生等量分配/释放；只增不减的 Caller 即泄漏点。

## 6. kdumpsys mm_site 输出

```
--- [kmm] used-heap by caller ---
       Bytes      Cnt     Caller
      197120      120     0x800f1234
      65536        2     0x80087654
      12345       40     <other>
     275001        -     TOTAL used (incl. blk hdr)
```
按 owner（调用者返回地址）聚合的 Top-N 行 + `<other>` 归并 + TOTAL。
**跨时间两次快照做 diff**，增长行即泄漏/增长点。dma 堆也会单独列出。

## 7. debug（debug_overview）全景输出结构

```
========== Heap Info  ==========      kmm/dma 两堆 HEAP/POOL 各一行
========== Task Info  ==========      pre task / current task + 全任务表(含栈水位)
========== Queue Info ==========      QueAddr TotalSize PeakNum CurrNum TaskWaiting
======== Buf Queue Info ========      同上，buf_queue 版
========== Sem Waiting ==========     只列有等待者的 sem
========= Mutex Waiting =========     MutexAddr TaskOwner NestCnt TaskWaiting
```
死锁/卡死判定就靠 Task Info 的 PEND 状态 + Mutex/Sem 的等待关系闭环。
所有对象链带损坏防护（Type error / walk aborted 提示出现时说明内存被踩）。

## 8. top 输出

```
Name               %CPU            Priority         Sched        Total
xxx_task           35.20           20               RR           12345
```
- %CPU 为采样周期内占比；`-d <ms>` 控制周期，`-t <ms>` 控制总时长，`-f` 落盘 CSV。
- 多核时每 CPU 一行 (CPU0/CPU1...)。

## 9. panic CLI 说明

崩溃 dump 完成后系统停在 panic shell（DEBUG_CONFIG_PANIC_CLI=1 默认开）：
- 可继续执行大部分只读诊断命令（taskbt/kdumpsys/p 等）。
- `rb` 重启退出；`$` 字符在 release 版也能触发进 panic CLI。
- NMI 触发的崩溃（panicNmiFlagSet）行为不同：dump 后也进 CLI。
- panic 期间 CLI 输出走 panic_print 直通 UART（不经 ulog 缓冲）。

## 10. ddr_stat / cache_count（vendor 命令，post_FSymTab）

- `ddr_stat`：DDR 带宽统计（ak_ddr_cache.c），性能瓶颈分析。
- `cache_count`：cache 命中/计数（同上）。
- `irqinfo`：各中断触发计数（ak_irq.c / ak_irq_v2.c）。
- `pm_suspend`：手动进入 suspend（功耗问题排查）。

## 11. 命令注册宏速查

```c
FINSH_FUNCTION_EXPORT_CMD(func, cmd, desc)      // 内核通用命令 (FSymTab)
FINSH_FUNCTION2_EXPORT_CMD(func, cmd, desc)     // AOS 内核命令
FINSH_FUNCTION3_EXPORT_CMD(func, cmd, desc)     // vendor 命令 (post_FSymTab)
FINSH_FUNCTION4_EXPORT_CMD(func, cmd, desc)     // 用户态命令
```
命令名即 `cmd` 参数，help 输出来自 desc。新增诊断命令参考 cli_dumpsys.c 末尾。
