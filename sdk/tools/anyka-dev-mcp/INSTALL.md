# anyka-dev-mcp 安装说明

一个包提供两个 MCP server + 一个跨平台启动器：

| 命令 | 端口 | 用途 |
|------|------|------|
| `uboot-upgrade-fw-mcp` | :8765 | U-Boot 阶段烧录（USB / UART / TFTP）；旧命令名 `scsi-upgrade-mcp` 兼容 |
| `uart-log-debug-mcp` | :8766 | 独占串口 + 日志分析/交互调试 + U-Boot 串口操作（附 :8771 raw-TCP 串口转发、:8781 烧录帧端口） |
| `anyka-dev-mcp` | — | 启动器：`start / stop / restart / status / set / config / clean-logs` |

要求：**Python 3.10 ~ 3.13**（3.14+ 暂不支持，见下方说明）。发布包只含主 wheel，依赖由 pip 从内网代理源解析。

> **Python 版本要求**：本包声明 `requires-python = ">=3.10,<3.14"`。
> 在 Python 3.14+ 上安装会报
> `ERROR: Package 'anyka-dev-mcp' requires a different Python: 3.14.x not in '<3.14,>=3.10'`——
> 这是预期行为，请换用 3.10~3.13（推荐 3.12）创建 venv。
> 上限的原因：本包已迁移到 `mcp>=2.0`，但 mcp 2.x 在 Python 3.14 下会要求
> `starlette>=0.48.0` / `anyio>=4.10`，该组合尚未在真机验证，待验证后放开。

> **本包不含 usb_burn_cli 二进制和固件 assets**——需自行准备并在第三步手动配置。
> **整套工具无需 sudo/root 运行**（Linux 下烧录走 udev/setcap 一次性授权，见第五节）。

---

## 一、Linux 安装

```bash
unzip anyka-dev-mcp-*.zip && cd anyka-dev-mcp-*/
python3 -m venv ~/.anyka-dev-mcp-venv
source ~/.anyka-dev-mcp-venv/bin/activate

# 系统依赖（内网无外网时由 IT 在内网源提供或离线 deb 安装）:
#   lrzsz   —— ZMODEM 文件传输（zmodem_upload/zmodem_download 工具）
#   tftpd-hpa —— TFTP 升级（uboot_upgrade_tftp 工具；板端 tftpboot 从本机取文件）
apt install lrzsz tftpd-hpa

# tftpd 生效：把待烧镜像放进 /srv/tftp（Ubuntu 默认根目录），并允许板子访问
# 目录权限需可读；若目录为空或路径不同，改 /etc/default/tftpd-hpa 的 TFTP_DIRECTORY 后
# sudo systemctl restart tftpd-hpa
sudo mkdir -p /srv/tftp && sudo chmod 755 /srv/tftp

# 安装主包（依赖自动从内网代理源解析）
pip install anyka_dev_mcp-*.whl

# 内网代理源不可用时显式指定（按实际环境替换）:
# pip install anyka_dev_mcp-*.whl \
#     --index-url http://172.29.5.180:8681/repository/pypi-proxy2/simple \
#     --trusted-host 172.29.5.180
```

## 二、Windows 安装（cmd，管理员）

以**管理员身份**打开 cmd（开始菜单搜 cmd → 右键"以管理员身份运行"）：

```bat
:: 解压（Win10+ 自带 tar 可解 zip；也可以右键 zip → "全部解压缩"，目录按实际版本名）
tar -xf anyka-dev-mcp-1.0.7.zip
cd anyka-dev-mcp-1.0.7

python -m venv %USERPROFILE%\.anyka-dev-mcp-venv
%USERPROFILE%\.anyka-dev-mcp-venv\Scripts\activate.bat

pip install anyka_dev_mcp-1.0.7-py3-none-any.whl
```

> - wheel 文件名按实际版本替换（解压目录里只有一个 `.whl`，`dir *.whl` 可确认）。
> - 不要写死 `py -3.12` 之类的版本号——目标机 Python 版本可能与后缀不匹配而报错，
>   用默认 `python`（激活的 venv 内）。若 `python` 报版本不符，见第一节版本要求。
> - SCSI 直通 `\\.\PhysicalDrive*` 需要管理员权限，建议在管理员终端里启动服务。
> - 推荐 `pip install anyka-dev-mcp[psutil]` 提升 `anyka-dev-mcp stop/status` 的进程校验精度。

## 三、准备 usb_burn_cli 与固件 assets（用户自备）

**烧录 CLI**（uboot-upgrade-fw-mcp 调用它做实际烧录）：

- Windows：在 Windows 上从源码仓库构建（本包对应源码版本见 `VERSION.txt`）：
  `cmake -B build && cmake --build build --config Release` → 产物 `build\usb_burn_cli.exe`
- Linux：同上构建得 `build/usb_burn_cli`（或向固件团队索取已构建二进制）

**assets 目录**：需包含烧录配置与工具侧文件——`config_uboot_nor.txt`（UTF-16 LE，勿转码保存！）、
`SDK_CPU_DDR2.ini`、`producer_39xx.bin`、`env_uboot.img`、`zerofile`（可向固件团队索取或从 SDK 仓库获取）。
待烧固件（`zImage` / `root.romfs` / `u-boot.bin` 等）后续通过 MCP 的 `upload_firmware` / `stage_local_file`
工具上传，或直接放入该目录。

## 四、配置（anyka-dev-mcp set 各参数）

```bash
anyka-dev-mcp set --assets-dir /opt/anyka/assets \
                  --cli-path /opt/anyka/bin/usb_burn_cli \
                  --serial /dev/ttyUSB0

# Windows cmd（COM 端口号根据实际情况填写）
anyka-dev-mcp set --assets-dir D:\anyka\assets --cli-path D:\anyka\bin\usb_burn_cli.exe
anyka-dev-mcp set --serial COM5

# AK3918AV130B：指定外挂 DDR 参数文件（相对路径按 assets 目录解析）
# 未显式设置时，若烧录配置无 external ddr path，默认使用 <assets>/ddr_800.ini
anyka-dev-mcp set --external-ddr AK3918AV130B/ddr_960.ini
```

| 参数 | 说明 |
|------|------|
| `--assets-dir <目录>` | 固件 assets 目录（含 config_uboot_nor.txt 等），设入 `ANYKA_BURN_ASSETS_DIR` |
| `--cli-path <文件>` | usb_burn_cli 可执行文件路径，设入 `ANYKA_BURN_CLI_PATH` |
| `--config-path <文件>` | 烧录配置文件路径（`config_uboot_nor.txt`）。**不设则默认取 `<assets_dir>/config_uboot_nor.txt`**；配置文件与 assets 目录分离时用，设入 `ANYKA_BURN_CONFIG_PATH` |
| `--external-ddr <文件>` | **仅 AK3918AV130B**：外挂 DDR 参数文件（`ddr_800.ini` / `ddr_960.ini`），烧录时以 `--external-ddr` 传给 CLI，覆盖配置里的 `external ddr path`。相对路径按 assets 目录解析；传空字符串清除。**未设置且烧录配置也未指定时，默认使用 `<assets>/ddr_800.ini`** |
| `--serial <设备>` | uart 服务自动连接的串口（Linux: `/dev/ttyUSB0`，Windows: `COM5`）。**可重复传入配置多串口**：`anyka-dev-mcp set --serial COM3 --serial COM4` — SSE 多 agent 可各看各的串口（所有 uart 工具支持可选 `serial_port` 参数选择目标串口，缺省用第 1 个） |
| `--clear-serial` | 取消自动连串口 |
| `--baud <速率>` | 串口波特率（默认 115200，多串口共用） |
| `--tcp-forward-port <端口>` | raw-TCP 串口转发基址端口（默认 8771；多串口时每串口 +1：8771/8772/…） |
| `--burn-port <端口>` | uart 烧录帧端口基址（默认 8781；多串口时每串口 +1：8781/8782/…）。`uart_burn_cli -c tcp://<host>:8781` 经该端口烧录，烧录期间 MCP 写工具自动返回 busy |

配置持久化到 `~/.anyka-mcp/config.json`（`anyka-dev-mcp config --show` 查看；
整个用户态目录可用环境变量 `ANYKA_MCP_HOME` 重定向）。
`anyka-dev-mcp start` 会据此生成两个 server 的 JSON 配置（`~/.anyka-mcp/upgrade_config.json`
与 `~/.anyka-mcp/uart_config.json`）并经 `--config` 传入；stdio 直连模式下不走
config.json，直接用 `claude mcp add --env` 传 `ANYKA_BURN_ASSETS_DIR` /
`ANYKA_BURN_CLI_PATH` / `ANYKA_BURN_CONFIG_PATH`。

## 五、启动与接入 Claude Code

```bash
anyka-dev-mcp start       # 后台启动两个 SSE 服务（默认绑 0.0.0.0，本机/远程均可接入）
anyka-dev-mcp status      # 显示真实局域网 IP 与各服务地址
```

**方式 A：SSE（配合 anyka-dev-mcp 后台服务；配置已由 config.json 注入）**

```bash
claude mcp add --transport sse uboot-upgrade http://127.0.0.1:8765/sse
claude mcp add --transport sse uart-log     http://127.0.0.1:8766/sse
# 远程机器接入: 把 127.0.0.1 换成 status 显示的真实 IP
```

**方式 B：stdio（Claude 自己起进程，无需先启动服务；路径用环境变量给）**

```bash
# Linux
claude mcp add uboot-upgrade --env ANYKA_BURN_ASSETS_DIR=/opt/anyka/assets \
    --env ANYKA_BURN_CLI_PATH=/opt/anyka/bin/usb_burn_cli \
    -- uboot-upgrade-fw-mcp --transport stdio
claude mcp add uart-log --env ANYKA_UART_SERIAL_PORT=/dev/ttyUSB0 \
    -- uart-log-debug-mcp --transport stdio

# uboot 服务需要知道 uart 服务地址（SSE 模式下启动器会自动注入；stdio 手工加时显式给）：
#   --env ANYKA_UART_MCP_URL=http://127.0.0.1:8766/sse

# Windows cmd（路径用 Windows 形式；claude mcp add 支持 --env + `--` 后接命令，无需 JSON 转义）
claude mcp add uboot-upgrade --env ANYKA_BURN_ASSETS_DIR=D:\anyka\assets --env ANYKA_BURN_CLI_PATH=D:\anyka\usb_burn_cli.exe -- %USERPROFILE%\.anyka-dev-mcp-venv\Scripts\uboot-upgrade-fw-mcp.exe --transport stdio
claude mcp add uart-log --env ANYKA_UART_SERIAL_PORT=COM5 -- %USERPROFILE%\.anyka-dev-mcp-venv\Scripts\uart-log-debug-mcp.exe --transport stdio
```

> uart-log 的串口也可用 `--config <uart_config.json>` 指定；若两者都没给，uart-log 会以
> 「未连接」状态启动（`claude mcp list` 显示 connected，但串口工具返回 Not connected），
> 便于先注册后配置。另可设 `ANYKA_UART_BAUD`（默认 115200）与
> `ANYKA_UART_TCP_PORT`（raw-TCP 串口转发端口，默认 9000）覆盖串口波特率与转发端口。

验证：`claude mcp list` 显示 connected；日志在 `~/.anyka-mcp/logs/`。

**Linux 烧录权限**：整套工具无需 sudo/root 运行。若 `scan_devices` 报权限不足，
由系统管理员一次性配置（部署 udev 规则 `KERNEL=="sg*", MODE="0660", GROUP="disk"`
并 `setcap cap_sys_rawio+ep <usb_burn_cli>`——注意每次重新编译 CLI 后 setcap 需重做），
之后普通用户即可烧录。

## 六、重装 / 卸载

以下操作都在装包的 venv 里做（默认 `~/.anyka-dev-mcp-venv`；Windows cmd 里是
`%USERPROFILE%\.anyka-dev-mcp-venv`，`source .../bin/activate` 换成
`...Scripts\activate.bat`，`rm -rf <目录>` 换成 `rmdir /s /q <目录>`）。

### 重装（升级到新包）

```bash
# 1. 停正在跑的服务
anyka-dev-mcp stop                    # 若服务不是 anyka-dev-mcp 启动的，用 pkill:
# pkill -f "[u]boot-upgrade-fw-mcp"   （Windows: taskkill /F /IM uboot-upgrade-fw-mcp.exe 等）
# 旧版本进程名为 scsi-upgrade-mcp，也要一并停掉
# pkill -f "[u]art-log-debug-mcp"

# 2. 若从 1.0.1 及更早版本升级（当时依赖 pin 为 mcp<2.0），先升级 mcp 到 2.x；
#    否则 server 是 2.x API 而 mcp 仍是 1.x，import 时报
#    "Server.__init__() got an unexpected keyword argument 'on_list_tools'"
source ~/.anyka-dev-mcp-venv/bin/activate
pip install "mcp>=2.0"

# 3. 重装（--no-deps 只换主包，不动依赖）
pip install --force-reinstall --no-deps anyka_dev_mcp-*.whl

# 4. 按原方式重启服务（配置在 ~/.anyka-mcp/config.json，重装不受影响，无需重新 set）
```

> 注意：新旧包版本号可能相同（如都是 1.0.0），重装必须带 `--force-reinstall`，
> 否则 pip 认为已安装会直接跳过。跨 mcp 1.x→2.x 的大版本升级务必执行第 2 步——
> `--no-deps` 不会自动升级已装的依赖。

### 卸载

```bash
# 1. 停服务（同上）

# 2. 卸载 pip 包
source ~/.anyka-dev-mcp-venv/bin/activate
pip uninstall anyka-dev-mcp

# 3. 清运行状态（按需）
rm -rf ~/.anyka-mcp               # config.json、日志、pidfile
rm -rf ~/.anyka-dev-mcp-venv      # 整个 venv 也不要了的话

# 4. 清 Claude Code 里注册的 MCP（如果加过）
claude mcp remove uboot-upgrade
claude mcp remove uart-log
```

### 卸载后再安装

解压发布 zip 后单装主包（见第一节），再 `anyka-dev-mcp set` 配置即可。

## 七、常见问题

| 现象 | 处理 |
|------|------|
| `pip install` 报 `requires a different Python: 3.14.x` | 换 Python 3.10~3.13 建 venv（见第一节版本要求），或在 INSTALL.md 所在目录确认包版本说明 |
| `pip install` 报找不到依赖 | 目标机可访问内网代理源；或按第一节注释显式 `--index-url` |
| `usb_burn_cli not found` | 第三/四步：构建或获取 CLI 后 `anyka-dev-mcp set --cli-path <路径>`，或设 `ANYKA_BURN_CLI_PATH` |
| `Assets directory not found` | 准备 assets 目录后 `anyka-dev-mcp set --assets-dir <路径>` |
| config 解析失败/找不到 | `anyka-dev-mcp set --config-path <config_uboot_nor.txt 路径>`；该文件是 UTF-16 LE，勿用文本编辑器转码保存 |
| 端口被占用 | `anyka-dev-mcp status` 查看；pidfile 过期会被自动清理 |
| scan_devices 扫不到设备 | Linux: 检查 udev 规则/sg 权限（见第五节）；Windows: 管理员运行 |
| 串口意外断开 | uart 服务会自动重连（退避重试），8771 TCP relay 在断连期间保持监听 |
| `uboot_upgrade_tftp` 报 `tftpboot did not report 'Bytes transferred'` | 主机未装/未起 `tftpd-hpa`（第一节）；或板端 `serverip` 没指向本机（调工具时传 `server_ip`）；或镜像不在 tftpd 根目录（默认 `/srv/tftp`） |

## 八、包完整性

```bash
sha256sum -c SHA256SUMS          # 解压目录下执行，全部 OK 即未被篡改/损坏
```
