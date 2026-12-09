# usb_burn_cli 安装说明

`usb_burn_cli` wheel 包内置 Anyka USB 烧录 CLI 的**三平台预编译二进制**（Windows x64 / Linux x86-64 / RPi aarch64），安装后提供与可执行文件同名的 `usb_burn_cli` 命令，运行时按当前操作系统与 CPU 架构自动选择对应二进制并透传全部参数。

**本包不包含固件 assets**（烧录配置 `config_uboot_nor.txt`、DDR INI、分区镜像等），烧录时仍通过 `-a/--assets` 指定 assets 目录。

---

## 一、安装

```bash
# 版本号以实际 whl 文件名为准
pip install usb_burn_cli-2.1.0-py3-none-any.whl
```

安装验证：

```bash
usb_burn_cli --version        # 应显示 usb_burn_cli v2.1.0 (built ...)
usb_burn_cli --help
usb_burn_cli --device-scan    # 需要接入处于 USB 烧录模式的 Anyka 设备
```

无 Python 环境时，也可直接从 wheel（zip 格式）中解出对应平台二进制使用：

```bash
unzip usb_burn_cli-2.1.0-py3-none-any.whl 'usb_burn_cli/bin/linux/*'
```

## 二、平台选择规则

| 运行环境 | 使用的内置二进制 | 说明 |
|---|---|---|
| Windows（任意架构） | `bin/windows/usb_burn_cli.exe` | x64 PE，SPTI 传输 |
| Linux + ARM（aarch64/armv7/armv6） | `bin/rpi/usb_burn_cli` | aarch64 ELF，**仅支持 64 位系统**（Raspberry Pi OS 64-bit 等） |
| Linux + 其他架构（x86-64 等） | `bin/linux/usb_burn_cli` | x86-64 ELF，SG_IO 传输 |

安装后包内固定结构（三个平台目录，可执行文件统一命名，Windows 加 `.exe`）：

```
usb_burn_cli/bin/
├── windows/usb_burn_cli.exe
├── linux/usb_burn_cli
└── rpi/usb_burn_cli
```

选择逻辑由入口脚本自动完成，无需配置；不支持的平台上命令会直接报错退出。

## 三、烧录用法（参数与原可执行文件完全一致）

```bash
# 整片烧录（ROMCODE / UPGRADE 模式自动识别）
usb_burn_cli -c <assets_dir>/config_uboot_nor.txt -a <assets_dir>

# 分区升级（可多分区，不整片擦除）
usb_burn_cli -p KERNEL
usb_burn_cli -p KERNEL --image /path/to/new/zImage
usb_burn_cli -p UBOOT:u-boot.bin -p KERNEL:zImage --no-reset

# 校验配置解析（无需设备）
usb_burn_cli --dry-run -c <config> -a <assets_dir>
```

完整参数见 `usb_burn_cli --help`。

## 四、Linux 权限设置（一次性）

Linux 下 SG_IO 访问不需要 sudo，但需完成一次性配置（对 wheel 内二进制同样适用）：

1. udev 规则：为 Anyka VID `2c91` 的 `/dev/sg*` 设备设置 `MODE="0666"`
2. 为当前安装位置的二进制添加 raw IO 能力：

```bash
BIN=$(python -c "import usb_burn_cli.cli as c; print(c.select_binary())")
sudo setcap cap_sys_rawio+ep "$BIN"
```

注意：**重新安装/升级 wheel 后需重新执行 setcap**。

## 五、卸载

```bash
pip uninstall usb_burn_cli
```

## 六、常见问题

| 现象 | 原因 | 处理 |
|---|---|---|
| `no bundled binary for this platform` | 平台不在支持列表（如 32 位 RPi 系统、macOS） | 使用 64 位 Linux/RPi 系统，或自行从源码构建 |
| Linux 扫描不到设备 | 未配置 udev 规则 / setcap 失效 | 按第四节重新配置 |
| `Permission denied` | 二进制无可执行位 | 重新执行命令即可（入口脚本会自动 chmod） |
| 烧录报找不到 config/assets | 本包不含 assets | `-c`/`-a` 指定实际的 assets 目录 |
