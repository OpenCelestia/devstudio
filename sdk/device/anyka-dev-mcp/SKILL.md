---
name: anyka-dev-mcp
description: >-
  全芯片平台的 Anyka USB 烧录与串口日志。发布包在 devstudio/sdk/tools/：
  usb_burn_cli 2.1.9 与 anyka-dev-mcp 2.0.2（uboot-upgrade-fw-mcp / 旧名 scsi-upgrade-mcp、
  uart-log-debug-mcp）。运行中的 Linux 板写分区仍走 Studio 7777。AOS 没有 exec，分区升级走这里。
  何时用：空板烧录、USB 烧录模式、串口重启进烧录、串口日志。
  When: USB burn mode, serial reboot into burn, or serial logs on any Anyka chip.
---

# Anyka USB 烧录与串口日志（全平台）

RTOS 推固件用 DevStudio 自己的命令，直接调用随包的 `usb_burn_cli`。资源目录优先 `out/<产品>/burntool/`（本次编译的镜像盖过厂商包）。Mira 的分区表是 `config_spl_nor_alios.txt`，不是厂商目录里的 `config_av130_*.txt`。

| 要推的内容 | 命令 |
|------------|------|
| 应用 | `devstudio device burn --product anypi_mira_dev --kind app --yes` |
| 部分固件 | `devstudio device burn --product anypi_mira_dev --kind part --parts KERNEL,CONFIG --yes` |
| 全固件 | `devstudio device burn --product anypi_mira_dev --kind full --yes` |
| 只看 USB 设备 | `devstudio device burn --scan` |

没有 `--yes` 只出计划。`app` 只写 `ROOTFS`：AOS 应用在 `root.romfs` 的 `user.strip.elf` 里。`full` 整片擦除，含 SPL/ENV/UBOOT。

下面的 MCP 包是同一条 USB 烧录通道的串口编排。Linux 已启动且 TCP 7777 能连上时，写分区仍用 `device firmware`。

CPU / 内存优化清单是 Sky39AV130 V1.03 SDK 的，见 [cpu-optimization.md](../../adapters/Sky39AV130_V1.03/tune/cpu-optimization.md) 和 [memory-optimization.md](../../adapters/Sky39AV130_V1.03/tune/memory-optimization.md)。

## 发布包

| 包 | 路径 | 作用 |
|----|------|------|
| `usb_burn_cli` 2.1.9 | `devstudio/sdk/tools/usb_burn_cli/` | 三平台预编译 CLI（Windows x64 / Linux x86-64 / RPi aarch64）。wheel 不含固件 |
| `anyka-dev-mcp` 2.0.2 | `devstudio/sdk/tools/anyka-dev-mcp/` | `uboot-upgrade-fw-mcp`（:8765，旧命令名 `scsi-upgrade-mcp` 仍可用）和 `uart-log-debug-mcp`（:8766；raw TCP :8771，烧录帧 :8781） |
| 安装步骤 | 两个目录下的 `INSTALL.md`；一键脚本在 `anyka-dev-mcp/scripts/` | Python **3.10–3.13** 单独 venv。和 DevStudio 自己的运行时分开装 |

固件、`producer_*.bin`、DDR ini、烧录 config 留在对应 SDK 的 `system/<SoC>/<V>/tools/burntool/`（或产品 overlay）。config 为 **UTF-16 LE**。Sky39AV130 V1.03 的表是 `config_av130_*.txt`，MCP 默认文件名 `config_uboot_nor.txt` 对不上时用 `--config-path` 指到实际文件。

串口号、板号、assets 目录沿用对话里已经给出的值。没有就用运行中 Ask 问。上游安装文档里的示例路径（如 `/dev/ttyUSB0`、某台机器的 assets）不要照抄。

## 串口归 uart，烧录归 uboot-upgrade

`uart-log-debug` 独占串口。烧录侧（`uboot-upgrade-fw-mcp` / 旧名 `scsi-upgrade`）只扫 USB / 编排升级，经 uart MCP 做串口动作，二者不争抢同一串口句柄。

两条进烧录的路，按系统选，不要混用：

| 系统 | 进烧录 | 注意 |
|------|--------|------|
| Linux，U-Boot 会停在 `=>` | `reboot`，CTRL+C，`scsi_upgrade` | 见下面的脚本。省略分区名会整片擦除 |
| AOS 快启（SPL 直接进内核） | 串口 shell 执行 `massboot` | 镜像里没有 `scsi_upgrade`。`massboot` 会先擦 flash，再枚举 USB 大容量设备。芯片 USB 口要先接到这台电脑，只接 CH340 不够。擦除之后用 `--kind full` |

`anyka-dev-mcp` **2.0.2** 已接线 `upgrade_firmware`（USB 一键：进烧录 + 烧录）。也可分步用 `enter_upgrade_mode` / `burn_partition`，或 DevStudio 的 `device burn`。另支持 `uboot_upgrade_uart`、`uboot_upgrade_tftp`（主机需 tftpd；Windows 可参考 `scripts/tftp_serve.py`）。

Linux 一次 `dbg_run_script` 跑完重启到进烧录模式（少几次往返）：

1. `send_raw` `0D`，清掉未发送的输入
2. `send` `reboot`，`wait: false`
3. `send_raw` `03`（CTRL+C），`expect` `=>`，`timeout` 1，`retry` 5
4. `send` `scsi_upgrade`，`expect` `USB|UPGRADE|MSC`，`timeout` 15

脚本返回成功后马上 `burn_partition`（带 `partition`、产品自己的 `assets_dir` 和 `config_path`）。CLI 自己会扫 USB。烧录成功后设备会复位；再用 `dbg_expect` 看是否起来。Linux 可等 `Starting kernel` 和登录提示。AOS 没有这套 Linux 启动行，等本产品的 `module_start` 或串口里实际的启动标志。

省略 `partition` 会整片擦除。移植完成后的升级带分区名。用户明确要求整片时才省略。

## 和 Studio 7777 怎么分工

| 情况 | 通道 |
|------|------|
| `CONFIG_OS_NAME=aos`（RTOS） | 本 skill。7777 只提供 `file`，`exec` / `reboot` 被拒绝，不用 `device firmware`。步骤见 [celestia-aos-port](../../../celestia/system/celestia-aos-port/SKILL.md)「固件升级」 |
| `CONFIG_OS_NAME=linux` 且 TCP 7777 能连上 | `devstudio device firmware`（usr 或 image）。引导分区不在运行中的系统里写。见 [celestia-studio](../../../celestia/device/celestia-studio/SKILL.md) |
| 空板，或已经在 USB 烧录模式 | 本 skill 的 `usb_burn_cli` / `burn_partition`（或已接线的 `upgrade_firmware`） |

Linux 上省略 `partition` 会整片擦除。移植完成后的升级带分区名。整片重烧等用户明确说了再做。

## uboot-upgrade-fw-mcp（旧名 scsi-upgrade-mcp）

| 工具 | 作用 |
|------|------|
| `upgrade_firmware` | USB 一键：串口进烧录再烧（2.0.2 已接线） |
| `enter_upgrade_mode` / `uboot_enter_upgrade_mode` | 只进 USB UPGRADE，随后可 `wait_for_device` + `burn_partition` |
| `burn_partition` | 设备已在烧录模式时直接烧。CLI 自己最多等 60 秒 |
| `uboot_upgrade_uart` / `uboot_upgrade_tftp` | U-Boot 阶段 UART / TFTP 升级（非 USB MSC 路径） |
| `wait_for_device` / `scan_devices` / `reboot_device` | 等或扫描 UPGRADE / ROMCODE、复位 |
| `uboot_cmd` / `uboot_status` / `uboot_partitions` / `uboot_env` / `uboot_load` / `uboot_reboot` | U-Boot 侧交互（经 uart MCP） |
| `get_config_info` / `list_partitions` / `get_version` | 看配置、分区、版本 |
| `upload_firmware` / `upload_firmware_from_url` / `stage_local_file` / `list_uploads` / `link_upload_to_assets` / `list_assets` | 把镜像放进 assets |

Linux 烧录权限按 `INSTALL.md`：udev（VID `2c91` / `04d6`，`sg*` 与 `sd*`）和 `setcap cap_sys_rawio+ep`。Windows 扫描 `\\.\PhysicalDrive*` 用管理员终端。一键安装见 `scripts/install_anyka_dev_mcp.ps1` / `.sh`。

## uart-log-debug-mcp

| 工具 | 作用 |
|------|------|
| `serial_status` | 串口是否连上 |
| `log_tail` / `log_grep` / `log_read` / `log_summary` / `log_errors` / `log_findings` / `log_detect_anomalies` / `log_boot_progress` / `log_level_stats` / `log_wait_for` | 看串口日志 |
| `dbg_send` / `dbg_expect` / `dbg_run_script` / `dbg_send_raw` / `dbg_interrupt` / `dbg_history` | 交互调试 |
| `tcp_forward_start` / `tcp_forward_stop` | 把串口转到 raw TCP，默认 8771 |
| `rules_list` / `rules_reload` | 默认规则在包内 `rules.json`（panic、U-Boot、Linux version）。AOS 启动行对不上这些规则时，加规则再 reload |
| `zmodem_upload` / `zmodem_download` | 板端 shell 有 `rz`/`sz` 时传文件。AOS 单 ELF 没有这个 shell，传文件用 studio 的 file 通道或 USB 烧录 |

Windows 走 UART/YMODEM 时，装包脚本可装 `scripts/windows-ymodem` 的 `sb`/`rb`（需 `pip install ymodem`）。FTDI 口建议 latency 1 ms：`scripts/set-ftdi-latency.ps1`；`scripts/restart_mcp.py` 启动前会检查并改写。

## 安装后接入

两个服务可以 SSE（8765 / 8766），也可以 stdio。环境变量：`ANYKA_BURN_ASSETS_DIR`、`ANYKA_BURN_CLI_PATH`、`ANYKA_BURN_CONFIG_PATH`、`ANYKA_UART_SERIAL_PORT`。配置落在 `~/.anyka-mcp/config.json`。命令细节以该版本 `INSTALL.md` 为准。已装旧版（如 1.0.4）时，用 `scripts/install_*.ps1|.sh` 按版本比对升级，勿混用两个 venv。
