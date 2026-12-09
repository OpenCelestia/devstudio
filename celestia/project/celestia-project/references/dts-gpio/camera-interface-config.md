# 摄像头接口配置速查（DVP / MIPI）

摄像头有两种接法，同一个 `&vi0` 节点下可能同时留着两套配置。**先看 `pinctrl-names` 判断实际用哪套**：

| `pinctrl-names` 含 | 实际模式 |
| --- | --- |
| `dvp0_12bits` / `dvp0_8bits` 等 | DVP |
| `csi0_sclk` / `mipi` | MIPI |

另一套配置即使还在文件里也不生效（模板残留）。

---

# 一、DVP 接口

## csi_dvp_din_swap

12 个值，对应 DVP 的 D0~D11 数据位：

```
csi_dvp_din_swap = <8 9 10 11 0 1 2 3 4 5 6 7>;
```

第 i 个值 v 表示「**DVP 数据位 i 取传感器实际输出的第 v 位**」。

读法示例：

```
D0  = 8   -> DVP 的 D0 接传感器的 bit8
D1  = 9   -> bit9
D2  = 10  -> bit10
D3  = 11  -> bit11
D4  = 0   -> bit0
...
D8  = 4   -> bit4
D11 = 7   -> bit7
```

上例是「高 4 位和低 8 位位置互换」。

## DVP 引脚

从 `*_pinctrl.h` 现查，各芯片不同，**命名也不同**：
AK2659 用 `XGPIO_NNN_FUNC_DVP_xxx`，AK3918AV130 用 `XGPIO_NNN_FUNC_CSI_xxx`
（`CSI_CLK / CSI_HSYNC / CSI_VSYNC / CSI_D0~D11`）。脚本两种都认，`CSI_CLK` 当作 PCLK。

| 信号 | AK2659 | AK3918AV130 |
| --- | --- | --- |
| PCLK / CLK | GPIO7 | GPIO100 |
| HSYNC | GPIO8 | GPIO9 |
| VSYNC | GPIO9 | GPIO10 |
| D0 | GPIO10 | GPIO17 |
| D1 | GPIO11 | GPIO18 |
| D2 | GPIO12 | GPIO19 |
| D3 | GPIO13 | GPIO20 |
| D4 | GPIO14 | GPIO23 |
| D5 | GPIO15 | GPIO21 |
| D6 | GPIO16 | GPIO22 |
| D7 | GPIO17 | GPIO99 |
| D8 | GPIO18 | GPIO102 |
| D9 | GPIO19 | GPIO101 |
| D10 | GPIO20 | GPIO78 |
| D11 | GPIO21 | GPIO79 |

## 常见错误

| 错误 | 后果 | 脚本能否检出 |
| --- | --- | --- |
| 数组不是 12 个 | D8~D11 缺配置，颜色错乱 | 能 |
| 值 >= 12 | 取到不存在的位 | 能 |
| 两个 DVP 位取同一个传感器位 | 数据重复，颜色异常 | 能 |
| 位映射与 sensor datasheet 不符 | 图像正常但颜色错 | 不能（需对照手册） |

---

# 二、MIPI 接口

摄像头走 MIPI CSI 时，`&vi0` 节点下有两个属性控制 lane 映射与差分极性。

## 两个属性

```
&vi0 {
    csi_mipi_lane_swap = <0x1 0x0 0x4 0x3 0x2 0x5>;   // MIPI_RX_L0~5
    csi_mipi_dndp_swap = <0 0 0 0 0 0>;               // 0: noswap; others: swap
};
```

### csi_mipi_lane_swap

6 个元素，依次对应**逻辑 lane** L0~L5。每个元素的值是**芯片 D-PHY 的通道编号**：

| 值 | 含义 |
| --- | --- |
| `0` | `SENSOR_D0` |
| `1` | `SENSOR_D1` |
| `2` | `SENSOR_D2` |
| `3` | `SENSOR_D3` |
| `4` | `SENSOR_C0` |
| `5` | `SENSOR_C1` |
| `0xF` | `MIPI_AS_GPIO`，该逻辑 lane 不用作 MIPI |

`D` 是数据通道（D0~D3），`C` 是时钟通道（C0/C1）。

**完整读法**：`dts 里第 i 个值 = v` 表示
「**逻辑 lane i 的信号来自 D-PHY 的 SENSOR_\<v\> 通道**」。

驱动侧的落地代码（`av130/ak_mipi_controller.c`）：

驱动侧逻辑（简化）：

```c
for (i = 0; i < 6; i++) {
    n = (mipi_lane_swap >> (i*4)) & 0xf;   // n = dts 里的值
    lane_swap(n, i);                        // 把逻辑 lane 号 i 填进通道 n
}
```

即：**dts 的值决定填哪条通道，数组下标是逻辑 lane 号**。

### csi_mipi_dndp_swap

同 6 个元素。`0` = 该 lane 的 D+/D- 不交换；非 `0` = 交换。
用于 PCB 上差分对画反时补救，不必改板。

## 常见写法

| 写法 | 含义 | 典型场景 |
| --- | --- | --- |
| `<0xF 0xF 0xF 0xF 0xF 0xF>` | 6 条全不用 | MIPI 关闭 |
| `<0xF 0xF 0xF 0x4 0x0 0x3>` | 只用 L3/L4/L5 | lane 数受限、双摄 |
| `<0x1 0x0 0x4 0x3 0x2 0x5>` | 6 条全用，D0/D1 与 D2/C0 互换 | 常见于 ov02b10 板 |
| `<0x0 0x4 0x2 0x3 0x1 0x5>` | 6 条全用，D1/C0 位置互换 | gc1084 板 |
| `<0xF 0x0 0x4 0xF 0x2 0x5>` | 用 4 条，L0/L3 不用 | 部分 sensor |

## 阅读方法

```
csi_mipi_lane_swap = <0x1 0x0 0x4 0x3 0x2 0x5>;

逻辑 lane   来自 D-PHY 通道
  L0    <-    SENSOR_D1      （0x1）
  L1    <-    SENSOR_D0      （0x0）   这两条与默认相反
  L2    <-    SENSOR_C0      （0x4）
  L3    <-    SENSOR_D3      （0x3）
  L4    <-    SENSOR_D2      （0x2）   这两条与默认相反
  L5    <-    SENSOR_C1      （0x5）
```

**默认顺序**（不重排时）是 `L0←D0, L1←D1, L2←D2, L3←D3, L4←C0, L5←C1`。

## 常见错误

| 错误 | 后果 | 脚本能否检出 |
| --- | --- | --- |
| 两个逻辑 lane 指向同一条 D-PHY 通道 | 寄存器字段被两次写入，后写覆盖前写；图像错乱/无图 | 能 |
| 出现 `0`~`5`、`0xF` 之外的值 | 驱动按位打包后行为未定义 | 能 |
| 只写了 5 个元素 | 第 6 条 lane 配置为 0 | 能 |
| dndp 元素个数和 lane 不一致 | 多余的 dndp 值影响不到任何 lane | 能 |
| lane 顺序和 sensor datasheet 不一致 | 图像正常但颜色/位置错 | 不能（需对照 sensor 手册） |

> 最后一条要特别注意：脚本只能检查**配置内部是否自洽**，无法判断这个排列是否符合
> 某颗 sensor 的 datasheet。改 lane 映射时仍然要对照 sensor 的数据手册和原理图。

## 注释里的符号表

板级 dts 通常在属性上方用注释给出符号名，帮助读懂数字：

```
/*
#define SENSOR_C1    5
#define SENSOR_C0    4
#define SENSOR_D3    3
#define SENSOR_D2    2
#define SENSOR_D1    1
#define SENSOR_D0    0

SENSOR_D0    //L0
SENSOR_C0    //L1
SENSOR_D1    //L2
SENSOR_D2    //L3
SENSOR_D3    //L4
SENSOR_C1    //L5
*/
csi_mipi_lane_swap = <0x1 0x0 0x4 0x3 0x2 0x5>;
```

脚本会把数字反查成符号名。上例实际值 `<0x1 0x0 0x4 ...>` 对应
`SENSOR_D1 / SENSOR_D0 / SENSOR_C0 / SENSOR_D3 / SENSOR_D2 / SENSOR_C1`，
与注释里给的示例顺序**并不一致**——示例只是默认建议，实际配置可以不同。
脚本会把差异列出来供参考，不当成错误。

**`MIPI_AS_GPIO`** 是个约定名字，值 15（即 `0xF`），表示该 lane 不用作 MIPI。
它不一定出现在 `#define` 里，脚本会补上。

## 差分对引脚（各芯片不同，从 pinctrl.h 现查）

每根逻辑 lane 占两个 GPIO：`LnP`（正）和 `LnN`（负）。**引脚号各芯片完全不一样**，
所以脚本一律从 `dts/include/<chip>_pinctrl.h` 里的
`XGPIO_NNN_FUNC_MIPI_RX_LnP/LnN` 宏现查，不硬编码。

| 芯片 | L0 | L1 | L2 | L3 | L4 | L5 |
| --- | --- | --- | --- | --- | --- | --- |
| AK2659 | 10/11 | 12/13 | 14/15 | 16/17 | 18/19 | 20/21 |
| AK3918AV130 | 99/100 | 101/102 | 103/104 | 78/79 | 72/73 | 74/75 |

（格式为 `P/N`）

注意 AK3918AV130 的 L0→GPIO99、L1→GPIO101、L4→GPIO72、L5→GPIO74，**不是连续的**——
这正是为什么必须查头文件而不是按规律推算。

**头文件宏名可能带笔误**：现有 AK3918AV130 头文件里写成
`XGPIO_0735_FUNC_MIPI_RX_L5N`（正确应为 `XGPIO_075`）。脚本不按末尾数字猜
（`0735` 的末尾两位 35 恰好是另一根真实引脚），而是按差分对规律推定
——*N 通道恒为 P 通道 + 1*（上表两列芯片都成立）——再用 pins 表核对；
推不出来就显示 `-` 并提示人工核对。

另外，头文件里同一根引脚通常还有 `DVP_Dx` 功能，两者是同一个物理引脚的可选项：

```
#define XGPIO_010_FUNC_GPIO10    0
#define XGPIO_010_FUNC_DVP_D0    1
#define XGPIO_010_FUNC_MIPI_RX_L0P 2      <- 功能号 2 才是 MIPI
```

## 硬件层面的对应

MIPI RX 的 D-PHY 通道与引脚的对应关系在芯片 TRM 里，不在 dts 里。dts 只描述
"逻辑 lane 走哪条 D-PHY 通道"，不描述"这条通道是哪些引脚"。

另外要注意，**功能复用和 lane 交换是两套独立配置**：

- **功能复用**：把 GPIO 复用成 MIPI 功能，按**逻辑 lane 号顺序**配置，
  只看 `lane_swap[i]` 是否为 `MIPI_AS_GPIO` 来决定跳过哪条；
- **通道映射**：把逻辑 lane 号填进 dts 指定的 D-PHY 通道字段。

所以改 `csi_mipi_lane_swap` 的数值只影响通道映射，不会改变哪些 GPIO 被复用成 MIPI。

驱动侧的打包方式（`parse_mipi()`）是把 6 个值各取低 4 位，按 `i*4` 位移拼成一个
32 位值下发给硬件；`0xF` 在这里就是"该字段填 15"，硬件据此把对应 lane 关闭。
具体是哪个寄存器、基址是什么，各芯片驱动不同，不在本 skill 的说明范围内。
