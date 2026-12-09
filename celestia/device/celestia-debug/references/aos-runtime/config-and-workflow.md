# 调试开关配置 与 典型工作流

## 1. 本板调试相关配置现状（sky3918av130-mk，vendor/anyka/board/sky3918av130-mk/k_config.h）

| 配置项 | 当前值 | 作用 |
|---|---|---|
| RHINO_CONFIG_MM_TLF | 1 | TLSF 堆管理（mm overview 依赖） |
| RHINO_CONFIG_MM_DEBUG | 1 | 块头 dye/owner/trace_id，kmmlk/kmmc/mm_site 依赖 |
| RHINO_CONFIG_MM_TRACE_LVL | 0 | 分配 backtrace 层数（0=不记，owner 仍有效） |
| RHINO_CONFIG_TASK_STACK_OVF_CHECK | 1 | 栈底魔数 + 切换时校验 |
| RHINO_CONFIG_SYS_STATS | 1 | task Runtime / top / latency 依赖 |
| RHINO_CONFIG_KOBJ_LIST | 1 | 任务/队列/互斥对象链遍历依赖 |
| DEBUG_CONFIG_BACKTRACE | 1 | panic 时自动 backtrace |
| DEBUG_CONFIG_PANIC_CLI | 1 | crash 后进 panic CLI |
| DEBUG_CONFIG_LAST_WORD | 1 | crash 日志存 flash（dpcrash 读取） |
| K_MM_LARGE_MALLOC_STATISTIC/TRACE | 1 (默认) | 大块分配追踪（32 条记录） |
| RHINO_CONFIG_CPUUSAGE_SYSCALL | y (.config) | 用户态 CPU 占用查询 |

修改配置方式：改 SDK 根 `config.mk`/defconfig 后 `./auto_build.sh <defconfig>` 重建；
板级覆盖优先看 `k_config.h`（#ifndef 包裹，.config 中已有值优先）。

## 2. 典型工作流

### 2.1 「系统跑几天就挂」泄漏排查
```
1. 挂机前: kfree -k 记录基线; watch -n 60 kfree 后台盯
2. 重启后立即: dpcrash 取上次崩溃日志; 亦查 reboot 原因
3. 基线 vs 挂前 diff → kdumpsys mm_site 两次快照 diff 找增长 caller
4. addr2line 解析 caller → 代码级确认（释放路径/错误分支漏 free）
5. 复杂场景: kmmlk 多轮 tag 差分
6. 若 MaxAlloc 掉而 Free 还有 → 碎片, 查频繁变长分配 (改固定池 mblk)
```

### 2.2 「功能线程无响应」卡死排查
```
1. kdumpsys task 找 State=PEND/SUS 的业务任务, 记 TID
2. taskbt <TID> 看栈 → 停在哪个 take/lock/recv
3. debug 看 Mutex/Sem 表: 谁持有目标对象? 该 owner 是否也 PEND?
4. 闭环 → 死锁(§1.3); 无闭环 → owner 卡死, 对 owner 递归执行 taskbt
5. 栈解析失败 → stack_dump <TID> 手工回溯
```

### 2.3 「偶发重启」崩溃排查
```
1. 串口常挂终端抓 panic dump（或事后 dpcrash）
2. 从 dump 提取 Kernel/Uspace backtrace 段存 txt
3. parseElf.sh / addr2line 定位首帧（第一个业务函数帧才是根因方向）
4. 结合寄存器: R0-R3 是 fault 访问参数, PC/LR 定位指令
5. 常见 fault 类型: data abort(野指针/越界) / undefined(函数指针踩坏/栈溢出跳飞)
6. 栈溢出类: dump 中 "Task : xxx Stack Overflow!" + KMinFreesize 佐证
```

### 2.4 「CPU 莫名高」排查
```
1. top -d 1000 观察谁高; 单任务高 → taskbt 定位函数
2. 无明显任务高但 CPU 满 → irqinfo 查中断风暴; latency 查关中断
3. 采样期 vs 业务负载对照, 必要时 top -f 落盘长跑分析
4. 疑 DDR 带宽 → ddr_stat
```

## 3. 常见踩坑

- **addr2line 结果全是 `??:0`**：elf 与日志版本不一致 / 用了 stripped.elf（换
  `image/aos.elf` 非 stripped）。
- **kmmlk 输出大量块**：tag 期间打印/ulog 分配都会计入，过滤 Caller 聚类再看。
- **mm_info 串口输出中断**：逐块输出太长被截断是已知问题，改用 mm_site。
- **taskbt 显示 `invalid lr`**：任务栈被踩或任务刚切换；改用 stack_dump 手工分析。
- **kdumpsys task 无 TID 列**：TID 列在 MM_DEBUG 关闭时不输出（本板已开）。
- **watch 不生效**：`watch -e` 先停旧的；同一时间只允许一个 watch。
- **panic CLI 里敲命令无响应**：确认串口终端没开流控；release 固件须先发 `$`。

## 4. 端到端示例：一次完整卡死诊断

```
(1) 设备假死, 串口接 115200 8N1:
    anka> kdumpsys task
    sensor_task   12   0   PEND   15   0   4096   1200   ...
    vi_task       15   0   RDY    10   0   4096   300    ...
(2) sensor_task 卡在 PEND:
    anka> taskbtn sensor_task
    ========== Kernel Call stack ==========
    backtrace : 0x8004A510   ← krhino_buf_queue_recv
    backtrace : 0x8021xxxx   ← 业务 recv
(3) anka> debug
    ======== Buf Queue Info ========
    0x8034b2c0  0x4000  peak 5  cur 0   vi_task      ← sensor 等的队列空, 生产者是 vi_task
(4) vi_task RDY 却不跑 → vi_task 消耗 CPU 但队列为空 → taskbtn vi_task:
    backtrace : 0x8003xxxx (memcpy) ... 业务循环 → vi 在死循环重采样/丢帧
(5) addr2line 0x8021xxxx / vi 业务帧 → 定位代码行
```

## 5. 相关内核 API（写代码时加保护/采集）

```c
krhino_task_stack_min_free(task, &free)     // 运行时栈水位(单位字)
krhino_task_status_get(task, &state)        // 查状态
krhino_mm_leak_chk / dumpsys 系列在 k_mm_debug.h
backtrace_task(task, print_func)            // k_backtrace.h, 任意任务栈回溯
krhino_owner_attach(addr, allocator)        // 自定义分配器记录 caller
k_err_proc(err)                             // 主动上 fatal(带 dump)
```
