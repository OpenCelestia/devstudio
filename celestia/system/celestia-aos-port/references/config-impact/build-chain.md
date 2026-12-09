# AOS 配置的生成链路与六个来源

> 知识库。判定某个具体配置项走哪条腿，用 SKILL.md 的主流程。
> 平台：AK3918AV130 / HM，repo 树 `mainline_11_11/new_driver_merge`，实测于 2026-11-19。

---

## 1. 主线：kconfig 那条腿

```
kconfig-mconf (menuconfig)
      ↓
   .config  ←  defconfig 覆盖
      ↓
  auto.conf  +  autoconf.h
      ↓
  编译单元（-include autoconf.h）
```

关键文件与路径：

| 环节 | 位置 |
|---|---|
| 顶层配置入口 | `os/kernel/Config.in`（只 `source` 各子模块） |
| 子模块配置 | 96 个 `Config.in` / `Kconfig`，如 `os/kernel/components/utilities/ulog/Config.in` |
| 内核默认配置 | `os/kernel/.defconfig` |
| 板级配置 | `os/kernel/vendor/anyka/configs/anyka_hm_defconfig` 等 |
| 项目配置 | `workbench/configs/hm.defconfig` 等 9 份 |
| 构建规则 | `os/kernel/build/build_rules/aos_kconfig.mk` |
| 产物 | `os/kernel/out/config/autoconf.h` |

`aos_kconfig.mk:76` 定义了三者关系：

```make
$(AOS_CONFIG) $(AOS_CONFIG_DIR)/auto.conf $(AOS_CONFIG_DIR)/autoconf.h: | $(KCONFIG_CONF)
```

`aos_target_config.mk:357` 把 autoconf.h 挂进每个编译单元：

```
Append "-include/--preinclude autoconf.h" to EXTRA_CFLAGS
```

所以**在 kconfig 体系内的配置项，头文件不用手动 include 就能用**。

## 2. 最大的坑：前缀不统一

AOS 的 kconfig 符号名**多数不带 `CONFIG_` 前缀**：

```kconfig
config ULOG_CONFIG_LOG_SIZE
    int "Max Length of Log Text"
    range 36 2048
    default 2048
```

生成到 `autoconf.h` 里是：

```c
#define ULOG_CONFIG_LOG_SIZE 2048
```

实测 `autoconf.h` 的 123 个定义中，只有 9 个带 `CONFIG_`。这些带前缀的几乎都来自 `vendor/anyka` 的 Config.in（如 `config USB_HOST_ATDEV` 写成 `CONFIG_USB_HOST_ATDEV`）。

**后果**：
- `grep -r CONFIG_XXX` 找不到大部分配置项
- 综合工程中两种风格并存，看代码时分不清某个宏是配置项还是普通常量
- 从 linux 迁移过来的开发者会以为配置没生效

处理：查询时两种写法都试，脚本已自动做（`resolve()` 里的 `variants`）。

## 3. 第二条腿：构建脚本 `-D`

很多开关根本不进 kconfig，直接在 Makefile 里加编译选项：

```make
# os/driver/rules.mk:226
CONFIG_REMAP ?= n
ifeq ($(CONFIG_REMAP),y)
  CFLAGS += -DCONFIG_REMAP=1
else
  CFLAGS += -DCONFIG_REMAP=0
endif
```

这类配置的特点：
- **改 `Config.in` 或 defconfig 完全不生效**，要改的是 `.mk`
- 值可能是 `0/1` 而不是 `y/n`
- 常从环境变量或上层 `config.mk` 转发（如 `workbench/scripts/build_driver.sh:14` 的 `export CONFIG_REMAP=$CONFIG_XIP`）

实测全树有 102 处 `-DCONFIG_*`。

## 4. 第三条腿：`GLOBAL_DEFINES +=`

AOS 构建系统的特有写法，效果等价于 `-D`，但不带 `-D` 前缀：

```make
# os/kernel/kernel/core/vfs/aos.mk:32
GLOBAL_DEFINES += CONFIG_VFS_LSOPEN
```

实测 162 处。这类定义**在正常 grep 配置项时最容易漏**——既不在一行 `#define` 里，也不在 `-D` 后面，只出现在 `aos.mk` 的一行赋值里。`CONFIG_VFS_LSOPEN` 就是一个典型：`lsof.c`、`vfs.c` 等 10 处 `#ifdef` 用它，但它不在任何 defconfig 或 autoconf.h 里。

## 5. 第四条腿：头文件里的 `#define` 兜底

三种写法，都算"有定义"：

```c
/* 1. 有守护的兜底默认值（最常见） */
#ifndef RHINO_CONFIG_USER_PRI_MAX
#define RHINO_CONFIG_USER_PRI_MAX            (RHINO_CONFIG_PRI_MAX - 2)
#endif

/* 2. 带条件分支的变体 */
#ifndef ULOG_CONFIG_POP_UDP
#define ULOG_POP_UDP_ENABLE       0
#else
#define ULOG_POP_UDP_ENABLE ULOG_CONFIG_POP_UDP
#endif

/* 3. 裸定义 */
#define PLATFORM_RTOS
```

`k_default_config.h` 是最典型的例子：整个 Rhino 内核的默认配置都在这一个头文件里，用 `#ifndef X / #define X <默认值> / #endif` 守护，kconfig 里没有对应条目。

**这就是为什么"代码引用了但配置里没有"不等于 bug**——它可能由头文件兜底。

判断是否为 include guard：名字以 `_H`/`_H_`/`_INCLUDED` 结尾，且值为空或 1。脚本按此排除。

## 6. 第五条腿：defconfig 的平台差异

同一个配置项在不同板子的 defconfig 里可能有不同值：

```
workbench/configs/hm.defconfig          CONFIG_REMAP=n
workbench/configs/sky39av130.defconfig  CONFIG_REMAP=y
```

脚本对 defconfig 值不一致会打 `⚠`。这种不一致是**平台行为差异的正常表达**，但需要知道：在 A 平台验证过的行为，B 平台不一定成立。

## 7. 优先级：改了不生效该查哪里

从高到低（后面的会被前面的覆盖）：

```
1. 构建脚本 -D / GLOBAL_DEFINES     ← 最高，直接进编译命令行
2. autoconf.h（由 kconfig 生成）     ← 注意:是上次构建的产物
3. 头文件 #define 兜底                ← 只在 1、2 都没有时生效
4. 代码里的 #ifndef 判断              ← 决定走哪个分支
```

实际排查顺序：

1. 脚本查 `结论` 那一行，先确认它是哪条腿管的
2. 若是 `-D` / `GLOBAL_DEFINES`，改 defconfig 必然不生效
3. 若是 kconfig，确认 `autoconf.h` 是不是重新生成过（看文件时间戳）
4. 若是头文件兜底，确认那个头文件确实被当前编译单元包含
5. 若脚本报"无任何定义"，看引用点里写的是 `#ifdef` 还是 `#if ==1`——前者只要出现就算真

## 8. 引用方式的语义差异

同一个开关，写法不同，行为不同：

```c
#ifdef CONFIG_FOO          // 定义了就成立，-DCONFIG_FOO=0 也算真
#if CONFIG_FOO             // 非零才成立，-DCONFIG_FOO=0 为假
#if (CONFIG_FOO == 1)      // 精确等于 1 才成立，未定义时为 0，静默失效
#if defined(CONFIG_FOO)    // 同 #ifdef
#if !CONFIG_FOO            // 未定义或为 0 都成立
```

混用是常见 bug 源。`CONFIG_REMAP` 的三处引用全是 `#if CONFIG_REMAP`（依赖非零），而构建脚本只会传 `0` 或 `1`，所以安全；但如果某处写成 `#ifdef CONFIG_REMAP`，那么 `-DCONFIG_REMAP=0` 时也会走 ON 分支，行为就反了。

## 9. 实测案例：`CONFIG_REMAP` 导致 initcall 掉级

这个案例串起了上面几条腿，值得记住：

```
workbench/config.mk  CONFIG_REMAP=y/n
        ↓ build_driver.sh:14  export CONFIG_REMAP=$CONFIG_XIP
os/driver/rules.mk:226  CONFIG_REMAP ?= n
        ↓ CFLAGS += -DCONFIG_REMAP=0/1
os_device.h:119  #if CONFIG_REMAP
        ↓ 展开不同的 initcall 等级
     ON  → AK_REMAP_INITCALL = OF_DEVICE_POST_INITCALL   (POST_LOAD_LEVEL0)
     OFF → AK_REMAP_INITCALL = OF_PREV_INITCALL          (PREV/LEVEL1)
```

HM 的 `hm.defconfig` 没有定义 `CONFIG_XIP`，所以 `CONFIG_REMAP` 展开为 0，`AK_REMAP_INITCALL` 落到 PREV 级。`ak_npu_register` 因此与 `cis-control`/`vi`/`venc` 挤进同一启动窗口，`ak_clk_enable(eCLK_NPU)` 提前执行，桥接层建链时资源已被占用。

**这个 bug 的经历正好说明为什么需要这个 skill**：只改 defconfig 找不到原因，因为 `CONFIG_REMAP` 根本不在 kconfig 体系里；`grep CONFIG_REMAP` 能看到定义点，但看不出它是"默认 n"还是"被转发成 0"。

## 10. 已知边界

- 脚本做静态文本分析，不展开宏、不求解 `Config.in` 的 `depends on` 依赖图
- 头文件里的 `#define` 只证明"某处定义过"，不证明"当前编译单元真的包含它"
- `autoconf.h` 是构建产物，可能过期
- 第三方树（uboot/lwip/mbedtls 等）有自己的配置体系，脚本默认跳过
- include guard 的识别靠命名约定（`_H` 结尾），命名不规范的头文件可能误判
