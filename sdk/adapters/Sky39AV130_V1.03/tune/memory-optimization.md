# 范围

Sky39AV130 V1.03 SDK。原文来自 `system/Sky39AV130/V1.03/tools/memory_optimization_summary.md`。该 SDK 的系统是 AOS，换页、reent-small 和内核池裁剪写在这份 SDK 的内核里。全平台比较两次 `mem_free_kb` 的方法在 [tune-memory](../../../tune/tune-memory/SKILL.md)。

# AK3918AV130 平台内存优化改动汇总（2026-07-18 ~ 2026-11-25）

> 用途：跨项目参考。汇总本项目（`sky39av130c` repo 工作区）自 2026-07-18 以来**实际减少 RAM 占用**的改动。
> 已剔除：纯性能/正确性改动、Flash 体积优化、U-Boot 侧改动、诊断工具、以及只改善「可分配性」但不减少占用的改动。
> 数据来源：各仓库 git log / commit 正文、`workbench/docs/resident_breakdown.md`、`workbench/docs/kernel_heap_breakdown.md`、`os/kernel/kernel/core/bengine/remap_design.md`、`os/driver/documentation/camera_driver.md`。
> 数值口径：「省 X KB」分三类——**常驻占用**（bss/data/代码，直接从 RAM 消失）、**物理池归还**（phymm 可用量增加）、**峰值下降**（运行期瞬时最高点降低，稳态不变）。

---

## 0. 涉及仓库

| 仓库 | 在内存优化中的角色 |
|------|------------------|
| `os/kernel` | 内存管理器（k_phymm/k_space/kmm）、MMU、XIP/remap 换页内核侧、lwip/ulog/pthread 参数、启动布局 |
| `os/driver` | ION/SMMU/DMA 分配、VI/PP/VENC/NPU 缓冲规划、buffer 共用、驱动线程栈 |
| `os/aos_bengine` | remap demand-paging 策略库（内核换页的预编译实现） |
| `workbench` | defconfig/DTS 内存与 ION 区域布局、构建开关透传 |
| `platform/core_module` | 中间件层：VPSS(ISP 配置加载)、MUX FIFO、OSAL mem、音频线程栈 |
| `platform/ext_module` | ITS/ATS/mbedtls 等扩展组件的内存裁剪 |
| `apps/rtsp` | 应用层：RTSP 缓冲、录像共享环、OSD、线程栈、NPU 模型装载 |

各仓库独立提交，无统一 Change-Id 关联，跨仓协同需按本文条目对账。

---

## 1. 收益排序总表（按对「可用 RAM」的贡献量级排序）

| # | 优化项 | 量级 | 类型 | 主要仓库 |
|---|--------|------|------|---------|
| 1 | 内核+应用代码 XIP/remap 按需换页（pre_load/post_load 拆分 + 驱逐回收） | **稳态 ~4MB**（常驻 1.8MB→~0.2MB，post_load ~2.5MB 归还 phymm，app text 不预占） | 稳态 + 池开销 | kernel / aos_bengine / driver / workbench |
| 2 | DMA / REMAP reserved 区按实测收紧 | **累计 1.6MB+**（多轮收紧，最终让出给 phymm） | 物理池归还 | workbench(DTS) |
| 3 | 主/次通道共享视频环 + 发送链路去 memcpy | **~1MB**（消除二次拷贝 + 缓冲冗余） | 稳态 | apps/rtsp |
| 4 | 次通道 YUV 双→单缓冲 | **-0.41MB** | 稳态 | workbench / apps / driver |
| 5 | ISP 配置文件流式加载（去 ISP_CFG_MAX_SIZE 预分配） | **峰值 -~500KB** | 峰值 | core_module |
| 6 | NPU/NNE 模型分片流式装载 + param DMA 分时共享 | **峰值 -400KB 级**（实例 436KB 临时块） | 峰值 | driver / core_module / apps |
| 7 | MUX 音视频 FIFO 缩减（视频 512→256K，音频 200→64K） | **-392KB** | 稳态 | core_module |
| 8 | 多目第三通道共用完整帧 buffer（FRAME_DONE 乒乓交接） | **~300KB**（第三通道 320×192 RGB888，单帧约 180KB） | 稳态 | driver / core_module / workbench / apps |
| 9 | DMA 堆首次创建规模下调（DMA_EXTEND_SIZE + TLF_BLK_SIZE） | **-312KB 物理** | 稳态 | kernel(板级 k_config) |
| 10 | remap 白盒测试代码默认不编译（CONFIG_REMAP_TEST=n） | **-312KB bss** | 稳态 | kernel / workbench |
| 11 | 主码流共享池默认 1MB→768KB 且运行时可配 | **-256KB** | 稳态 | apps/rtsp |
| 12 | 堆扩展粒度下调（512K→256K→128K） | **~256KB**（溢出不驻留） | 稳态 | kernel |
| 13 | 线程栈按实测峰值裁剪（内核/驱动/wifi/audio/rtsp） | **-100KB ~ -200KB** | 稳态 | kernel / driver / core_module / apps |
| 14 | lwip 参数瘦身（MEM_SIZE/PBUF/TCP_WND/SND_BUF/IPv6） | **-100~150KB 常驻**（HM 实测 -32,808B） | 稳态 | kernel(板级 lwipopts.h) |
| 15 | 设备树释放（CONFIG_DTB_RELEASE） | **-128KB**（64KB 内核堆 + 64KB 回 phymm） | 稳态 | kernel / driver / workbench |
| 16 | RTSP 客户端规格 4→2 | **-128KB** | 稳态 | apps/rtsp |
| 17 | VENC 参考帧压缩（FBC）+ MVVRange_factor 调 0xFFFF | **DMA -75KB** | 稳态 | driver / 编码库 |
| 18 | RTSP IPC 遗留大 BSS 裁剪 | **-70KB BSS** | 稳态 | apps/rtsp |
| 19 | newlib reent-small（每任务 `_reent` 1064→96B） | **-58.6KB** | 稳态 | toolchain / kernel / workbench |
| 20 | ulog 异步日志缓冲 64K→16K | **-48KB** | 稳态 | kernel |
| 21 | syscall 分发表稠密化 | **-37.7KB 常驻 rodata** | 稳态 | kernel |
| 22 | MMU L2 页表池可配（128→104 张） | **-24KB bss** | 稳态 | kernel / workbench |
| 23 | ITS 连接数 4→1（按内存 SKU） | **数个 16KB 线程栈** | 稳态 | ext_module |
| 24 | OSD 2bpp 色深 + 画布按内容收缩 | **OSD 显存约减半** | 稳态 | apps / core_module |

> 第 1 项体量最大但风险与工作量也最大（涉及启动时序、异常上下文换页、SFC 并发）；后续项目若无 16MB 级极限压力，建议优先复制第 2、4、7、9~15 项这些**性价比高的通用项**。

---

## 2. 分类详解

### 2.1 代码换页 / XIP（第 1 项）

让内核与应用代码不全量常驻 DDR，按需从 Flash 换页。

**分层设计**

| 层 | 内容 | 仓库 |
|----|------|------|
| 内核代码分两段 | `pre_load`（早期启动 + 缺页异常闭包 + 共享 libc helper，常驻）/ `post_load`（驱动、fs、vfs、mtd、sdio、libc printf 链、冷 .o，可换出） | kernel（`link.ld.S`、`post_load.c`） |
| demand-paging 策略库 | 4KB 页池、bitmap + 槽表、FIFO + 再缺页(LFU) 驱逐、pin | aos_bengine（`remap_pool.c`、`bengine_dload.c`） |
| 缺页重灌数据源 | SFC quad-read(0x6b) + DMA 读 4KB 页 | aos_bengine / driver |
| 双池 + 地址路由 | 内核池 / app 池分离，避免 app 缺页风暴挤掉内核热页 | kernel / workbench(DTS) |
| 三模式 | 非 remap / 仅 app swap / app+kernel swap，宏体系隔离 | kernel |
| 驱动初始化门控 | media 驱动 initcall 按 `CONFIG_REMAP` 决定放 post_load | driver |

**实测收益**（`remap_design.md §4`、`resident_breakdown.md`）

| 指标 | 改造前 | 改造后 |
|------|--------|--------|
| 内核 pre_load 常驻 | ~1.8MB（全量） | **~316KB → 166KB（真实常驻，扣 evict）** |
| post_load text 占 DDR | ~2.5MB | evict 后**归还 phymm** |
| remap 池开销 | — | 1.4MB（内核 640KB + app 768KB，DTS 单源配置） |
| 常驻内存演进 | 851KB → 316KB → 270KB → 229KB → 198KB → **166KB** | 逐阶段回收 |

**关键工程要点（移植必读）**

1. **缺页异常路径上的代码必须常驻**（`vector_s.o` 异常向量处理体、ARM/Thumb interworking stub、关 MMU 的 `hal_reboot` 路径）。任何一条被换出都会 fault-in-fault 无限嵌套。项目用 `closure`（`.resident_text`）约 92KB 固化，不可动。
2. **fault 路径不得依赖 mutex/信号量/堆**：SFC 驱动读在异常上下文不可用，需独立的 lock-free CPU-FIFO 或预编排 DMA 读，且要做 load-window IRQ 保护（防止与驱动的 `spi_flash_read` 并发踩 SFC）。
3. **fault 路径不能用 libc printk**：需自带 mini formatter 直写 UART（`remap_printk`）；注意 UART TX 字节在 `bits[23:16]`。
4. **MMU 页表必须覆盖 post_load 段**：`g_memmaps` 遗漏 `.post_text` region 会在换页首访时 fault。
5. **驱逐回收要用 `k_phymm_unreserve`**，仅 `k_pgt_remove` 只是解除映射，物理页仍记为 reserved。
6. **meminfo 口径**：Resident 需扣除已 evict 回收部分，否则统计虚高（曾虚高 2MB）。
7. **工具链一致性**：内核若开 reent-small，bengine 预编译库必须用同一工具链重编（`struct _reent` 1064B vs 96B，链接无告警、运行期必崩）。
8. **驱逐候选必须验证运行期 caller**：把 `soc_impl`（调度统计）/`ak_av130_clk`（remap 重灌、udelay）这类中断上下文热路径下放，会因中断上下文缺页加深内核栈溢出，必须移回常驻。

### 2.2 预留区与池（第 4 项）

**DMA / REMAP reserved 区按实测收紧**（workbench DTS，`sky_ak3918av130_16m.dtsi`）

演进过程（体现调参方法：先大预留保证跑通，再按实测逐级收紧）：

| 阶段 | DMA_MEMORY_SIZE |
|------|-----------------|
| 初始 | 10M (0xA00000) |
| `cade57e7` 08-24 | 9.25M |
| `551da7df` | 9M (0x900000) |
| `cabdb8da` | 8.625M (0x8A0000) |
| `867c3fa2` 10-08（次通道单缓冲） | 8.41M (0x836800)，**-0.41MB** |
| `e08be268`（1MP 单目版） | 6556K → 6320K |

同时 REMAP 池 1M → 768K，后拆双池（内核 640K + app 768K）。

**内存 SKU 化 DTS**：按 `CONFIG_MEM_TYPE`（8+0 / 8+4 / 8+8 / 8+16 / 8+8+8 / 8+32）条件生成 `/memory` 与 ION region，避免硬件没有 PSRAM1 时仍声明对应内存段（`c1faf2c9` 等）。

### 2.3 堆与分配粒度（第 9、11 项）

| 改动 | 效果 | 提交 |
|------|------|------|
| `RHINO_CONFIG_MM_EXTEND_SIZE` 512K→256K | 少量溢出不再一次占满 512K，**净省 ~256KB 物理** | `1515a8891` / `a1c01cb72` |
| 16M/32M 档再降到 128K | 同上，进一步降低未使用驻留 | `68f7696be` |
| `RHINO_CONFIG_DMA_EXTEND_SIZE` 512K→256K + `TLF_BLK_SIZE` 64K→8K | 首次 DMA 堆 580KB→268KB，**-312KB 物理** | `0a88a7496` |
| 快启档 DMA 扩展 200K→256K（区分快启/常电） | 快启场景够用、常电不多占 | `b24df1921` + `fcf95c5d3` |

**重要约束**：`MM_EXTEND_SIZE` 下限是「≥ 单次最大 kmm 分配需求」（本项目 ISP 124KB），低于会触发 `k_mm_large_malloc` 走整页路由，反而恶化。

### 2.4 静态内存 / BSS / 栈（第 9、10、13、14、15、18、19、20、21、22 项）

**a) 不编译即不存在（最干净）**

- remap 白盒测试（`remap_test.c` + `remap_sfc.c` 测试命令段）用 `CONFIG_REMAP_TEST` 包裹，默认关，**bss 1172KB→860KB**（`687c58858`）。教训：测试代码的线程栈/比对缓冲会常驻 bss。
- RTSP 裁剪 IPC 遗留：`config_users_t.user[100]`（~41KB）、`audio/video_save_bufs`（~19KB）、`video_send_bufs_small` 等死代码常驻 BSS，用 `#if 0` 移除 + `MAX_BUF_NUM 100→32`、`RING_SLOT_NUM 64→32`，**-70KB BSS**（`dc5bbcd`）。

**b) 结构体与常量表瘦身**

- newlib `_reent` 1064B→96B（每任务 -968B × 46 任务 = **-58.6KB**）：需**重编 newlib**（`--enable-newlib-reent-small`），不能只改 CFLAGS；配套修 `__getreent`（内核 libc 与 uspace libc 各有一份 `__sf[3]`，会串到内核地址导致 Permission fault）。
- syscall 分发表稠密化：`syscall_tbl` 由稀疏指针表改为紧凑表，**rodata 38.9KB→1.2KB**（`e26171a5e`）。
- MMU L2 页表池做成编译期可配（128→104 张，按上板实测峰值 ×1.5 取 8 的倍数），**-24KB**（`68891744d`）。

**c) 线程栈按实测裁剪（风险最高，必须留余量）**

| 对象 | 原值 | 新值 | 依据 |
|------|------|------|------|
| 58 个内核任务 KStackSize | 保守值 | 峰值 ×1.3 对齐 1K | 实测可回收 ~99KB |
| 驱动线程（ISP/exfat/UHC/VENC/WiFi） | 8K/6K/4K/8K/4K | 4K/2K/2K/5K/2.5K（16M/32M 档） | 实测最大用量 |
| atbm wifi 线程 | 8K | 4K | 实测 1848B |
| 音频 AI/AO/VQE 15 线程 | 16K | 8K | 实测 ~4K |
| RTSP 对讲 4 线程 | 20K | 8K | 实测 ≤6K |
| RTSP jpeg/svp/osd/mux 线程 | 默认 | 显式 4096 | 支持线程级覆盖 |

**注意（重要教训）**：全局内核栈 `CONFIG_STACK_TRIM`（4096→2048）在 sky39av130c 720p/1080p 上**被禁用**——极限负载下栈余量不足导致不稳定（`4f7b7659`）。深度路径（RTSP over TLS 发送、录像合成）需要 6144。**按线程显式指定**比全局裁剪安全得多。

**d) 设备树释放（第 15 项）**

- `CONFIG_DTB_RELEASE`：驱动 LEVEL0/LEVEL1 初始化完成后释放 unflatten 树（~64KB，内核堆）+ flat blob（~64KB，SRAM 物理池），`of_root=NULL`。
- 前置条件：所有「运行时（open/ioctl）才访问 of_」的驱动改为 **probe 阶段缓存配置**（本项目改了 4 个驱动；venc lazy probe 漏改导致 DTB 释放后首次起流 Data Abort，`2e047f102`）。
- 收益：启动基线内核堆 328→264KB，RTSP 稳态 1124→887KB。

**e) 协议栈常驻池**

- lwip：`MEM_SIZE` 200K→100K→150K（改组内分配器），`PBUF_POOL_SIZE` 256→32→24，`TCP_WND` 30→8→16 ×MSS，`TCP_SND_BUF` 90→32→16 ×MSS，关 IPv6。AV130 板级合计 **-100KB 常驻**；HM 版 map 实测 **-32,808B**。
- ulog 异步缓冲 64K→16K（**-48KB**）。

### 2.5 多媒体 buffer 复用与压缩（第 2、5、17、24 项）

**a) 多目第三通道共用完整帧 buffer（约 300KB）**

- 多目场景同一 `chn_id` 的两个 `FRAME_DONE` 通道共用一块完整帧 DMA，乒乓交接（`capture` + `halt_list` 双链表），前提是 ISP **单帧交替采集**（连续帧模式会互相覆盖，驱动直接 `-EBUSY` 拒绝切换）。
- 量级取决于第三通道分辨率，本项目为 **320×192、RGB888 line-interlaced**（`td_chn_data_type=4`），驱动按 `sizeimage = bytesperline × height` 计算，`320×3=960B/行 × 192 ≈ 180KB/帧`；双目两路省下的是一整帧（~180KB），加上关联结构/对齐约 **300KB 量级**，不是主码流量级。
- 释放权移交：先释放在用方若对端 `users>0`，把释放权交给对端，不提前 free。
- 涉及：driver（`video.c` 的 `ak_vb2_dc_alloc/put` 共享分支、帧中断缴械）+ core_module（`ak_vi_set_chn_attr_ex2` 的 `share_buf_enable`）+ workbench（DTS `th_chn_frame_mode_buf_share`）+ apps（ini `td_chn_frame_buf_share`）。

**b) 单目单 buffer 通道（次/第三通道 frame_depth=1）**

- 一帧 buffer 就省一帧，但原本帧率减半 + 偶发卡死（buffer 归还时才重武装，与 frame-done ISR 竞态导致中断丢失）。
- 解法：QBUF 路径**局部重武装**（关中断 + 复检 capture_buf_id），不调全局 `dual_start_capturing_new_one()`。
- 这是「省内存必须配套驱动的正确性修复」的典型。

**c) 编码侧**

- 参考帧压缩（FBC）：`uFbcMaxBufSizeRatio=70%`，rec/ref 帧压缩存储。
- `MVVRange_factor` 40 → 0xFFFF：使用最小 rec/ref buffer，**DMA -75KB**（码率影响实测不明显）。
- JPEG 通道 `bUseExtStreamBuf` 遵循配置，避免编码库再向 ION 申请 `w*h*3/8` 码流缓冲与平台层重复。

**d) 次通道 YUV 双→单缓冲**：`sub_chn_buf 2→1`，同步把 DMA 预留从 8.625M 收到 8.41M，**-0.41MB**。

**e) OSD 显存**

- 画布宽度按实际字符串/时间格式计算（不再固定取 `osd_width`）；
- 4bpp → **2bpp**（4 色板：透明/白/黑/蓝），显存减半；
- AOV 场景主/子码流区分字号（32/16），rect 缩为单字宽。

**f) NPU 模型装载（峰值类）**

- **分片流式装载**：驱动维护环形缓冲 + worker，用户态 ioctl 分片喂入，header+network 进普通内存、param 分块直读进 DMA，**不再整包 436KB 进内核堆**。
- **param 分时共享**（`AK_NPU_SUPPORT_PARAM_SHARD`）：param 留在文件，Run 期按换入单元重读，大幅降低 DMA param 常驻。
- **NNE 动态内存多模型推理**：feature buffer 在 run 开始分配、结束释放，多模型共享同一 DMA pool。
- **SVP param 运行时装载**：`svp_param_load_mode` 可配（1/2/3），以每帧耗时换 DMA param 占用下降。

### 2.6 应用层（第 3、12、16 项）

- **主通道共享视频环**：1MB arena + 128 槽 + first-fit 分配器，RTSP 与录像通过 64bit seq 句柄引用同一份内存，`pending_mask`/`in_use_mask` 双掩码引用计数，消除主码流二次拷贝。
- **发送链路去 memcpy**：`peek/pop` 不消费分发、`get_ptr` 移交所有权，删除 `chunnel->video_send_buf` 与 `client->send_buf` 两块冗余缓冲，环形深度 8→4 / 20→5，按实际使能通道数初始化。
- **客户端规格 4→2**：每客户端 3 线程、~50KB 栈，**-128KB**。
- **客户端缓冲懒分配**：未使用槽位零开销（`rtsp_alloc_client_bufs` 在 accept 时分配）。
- **子码流发送缓冲按码率比例动态分配**：`[128KB, 512KB]` 区间按 `sub_kbps/main_kbps` 缩放。
- **主码流共享池运行时可配**：`main_pool_kbytes`，默认 768KB（原编译期写死 1MB，**-256KB**），越界钳到 `[64KB, 8MB]`。

### 2.7 泄漏修复（典型）

| 泄漏点 | 大小 | 提交 |
|--------|------|------|
| venc 通道销毁未释放 `chn_aov_sem` | ~203B + 2 个堆块 / 通道 | `cb838fd20` |
| exfat `translate_relative_path` 三处错误路径 | 多次 | `zuojinyao` 11-13 |
| mtab 按挂载点删除永远匹配首行 | 每次卸载 | `luoweiye` 11-19 |
| 音频 OpenFilter 重复打开不释放旧实例 | 每次设置音效 | `zuojinyao` 11-12 |
| lwip 发送缓存过大导致堆耗尽 | 修复 Chunk | `6b95d91c7` |
| RTSP 未使用的 `malloc(1024)` + param 未释放 | — | `f3d2e98` |

---

## 3. 跨仓库协同改动清单（去重说明）

以下改动在多个仓库各有提交，本文已合并为一条，参考时请整套移植：

| 事项 | 涉及仓库与提交 |
|------|---------------|
| XIP/remap 整套 | kernel（`link.ld.S`/`post_load.c`/`remap_pool.c`）+ aos_bengine（预编译库）+ driver（initcall 门控）+ workbench（`CONFIG_XIP` 透传、DTS 双池节点） |
| 多目第三通道共用 frame buffer | driver `4eba9cf3e` + core_module（`ak_vi_set_chn_attr_ex2`）+ workbench DTS + apps ini + driver 文档 `c71b5a81f` |
| 次通道单 buffer | workbench `867c3fa2`（DTS + ini）+ driver `6676016b7`（局部重武装） |
| 设备树释放 | kernel `2579d909d` + driver（4 个驱动 probe 缓存 + venc 修复 `2e047f102`）+ workbench `022592dc` |
| reent-small | toolchain（重编 newlib）+ workbench（`CONFIG_REENT_SMALL` + 工具链路径 + 一致性校验）+ kernel（`__getreent` 修复）+ aos_bengine（库重编校验 `17e4ff5`） |
| lwip 瘦身 | kernel 板级 `lwipopts.h` 多轮 + workbench（16M/32M 档宏） |
| NNE/NNA 流式装载 | driver（ioctl + worker）+ core_module（`libplat_nne` 接口）+ apps（ini `svp_load_mode`） |
| RTSP 共享视频环 | apps/rtsp `b5322b3` + core_module mux（slot 池）+ workbench ini |

---

## 4. 移植建议

**可直接照搬（低风险、收益确定）**
1. 测试代码 / 未使用功能用编译开关关掉。
2. BSS 中的固定大数组（账号表、dump 缓冲、测试缓冲）审查并裁剪。
3. lwip / ulog / 线程栈按实测分档裁剪（先加「实测峰值」手段）。
4. 堆扩展粒度下调到「略大于单次最大分配」。
5. DTB 释放（前提：全部驱动 probe 阶段缓存 of_ 配置）。
6. 线程内核栈按线程显式指定，不用全局裁剪。
7. reserved 区按上板实测逐级收紧（先大后小，每步验证）。

**需谨慎评估（收益大、风险高）**
- XIP/remap 换页：先固化 fault 闭包，再逐段下放；每次下放都要验证「运行期 caller」。
- 代码共享 buffer / 单 buffer：必须配套驱动的交接与重武装正确性设计。
- ION/SMMU 重构：改动面覆盖 vi/pp/venc/npu，需全部模块回归。

**本项目踩过并回退的坑（不要重复）**

| 回退项 | 原因 |
|--------|------|
| 全局内核栈 `CONFIG_STACK_TRIM`（4096→2048） | 极限负载栈余量不足，不稳定；改为按线程指定 |
| `lwip MEMP_MEM_MALLOC=1` | 统一走 `mem_malloc` 后出现系统卡死 |
| DMA 扩展量子调到 128KB | WiFi 首次触发时内存台阶/性能问题，回退 512KB（后改 256KB 分档） |
| pre_load path-B（早期启动代码也 demand-page） | `load_addr` 映射间歇失败；改走 path-A（冷 .o 下放 post_load） |
| `__init` 段回收 | 机制可行但收益仅 ~12KB |
| 音频线程栈过度裁剪（64M DDR） | 深度路径栈溢出 |

---

## 5. 一句话总结

> 内存优化的收益曲线：**先「不编译/不分配」（测试代码、死代码、静态大数组）→ 再「按实测裁剪参数」（栈、堆粒度、协议栈池、reserved 区）→ 再做「buffer 复用与压缩」（通道共用、参考帧压缩、流式装载）→ 最后才考虑「代码换页/XIP」**。前三阶段通常能在 2~4 周拿到 1MB 级收益且风险可控；第四阶段单体收益可达 4MB，但需重构启动时序、异常路径与驱动并发，投入和风险都高一个数量级。
