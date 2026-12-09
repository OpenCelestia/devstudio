# Windows 端 YMODEM 传输脚本（sb / rb）

U-Boot 模式 UART 升级（`uboot_upgrade_uart` / `uboot_load`）需要宿主端有 lrzsz 风格的
YMODEM 发送器 `sb`。Windows 默认没有 lrzsz，这里用纯 Python 的 `ymodem` 包实现
`sb`（发送）和 `rb`（接收），协议字节走 stdin/stdout，由调用方桥接到串口。

## 依赖（Windows 必须 pip 安装）

```bat
:: 在线
python -m pip install ymodem

:: 内网镜像（本机实测可用）
python -m pip install ymodem ^
  -i http://172.29.5.180:8681/repository/pypi-proxy2/simple ^
  --trusted-host 172.29.5.180
```

`ymodem` 是纯 Python 包（依赖 `pyserial`、`ordered-set`），无需 lrzsz / Cygwin / MSYS2。
不要用 `xmodem` 包：它不支持 YMODEM。

## 安装成 sb.exe / rb.exe（推荐）

在上述 venv 里执行：

```bat
cd <本目录>
python -m pip install . --no-deps
```

`pyproject.toml` 会生成两个控制台脚本：`sb`（`send_main`）和 `rb`（`recv_main`），
位于 `<venv>\Scripts\sb.exe` / `rb.exe`。MCP 按 PATH 查找 `sb`，把该 `Scripts` 目录加入 PATH 即可。

> 若 `pip install .` 因离线/缺 wheel 失败，可直接把 `sb_shim.py` 拷到 venv 的
> `Lib\site-packages\`，再用已有的启动器调用；或直接 `python sb.py ...`。

## 直接调用

```bat
:: 发送（stdin/stdout 已被串口桥接；本脚本不自己开 COM 口）
python sb.py -q --ymodem -b <file>

:: 接收
python rb.py --out <目录>
```

## 行为说明

- `sb_shim.py` 是共同实现；`sb.py` / `rb.py` 只是两个入口。
- `sb` 发送完成后会补发 `CAN CAN CAN` 并等 1 s：U-Boot 若未接受批量结束帧会一直等下一个
  文件头、不打印 `## Total Size`，补 CAN 可强制收尾（否则 MCP 会超时误报，数据其实已在 RAM）。
- **只支持 YMODEM**（另接受 XMODEM 发送）。ZMODEM（`sz`/`rz`）未实现；`sx`/`rx` 不提供
  （`ymodem` 的 XMODEM 接收分支不开输出文件，必失败）。
- 诊断信息只走 stderr；stdout 只允许协议字节。

## 性能（2026-11-25 实测，AV130 / COM8 @921600）

- YMODEM 发送用 **1024 字节数据帧（STX）**，XMODEM 仍用 128 字节。YMODEM 是停等协议，
  每帧一个主机↔板子往返；1 KB 帧把 8 倍数据塞进同一个往返。
- 主要瓶颈是 **FTDI latency timer**：默认 16 ms 时每帧固定等 16 ms（KERNEL 950,976 B
  用 128 B 帧要 124.9 s）；改成 1 ms（注册表 `...\FTDIBUS\<实例>\0000\Device Parameters\LatencyTimer`
  = 1，然后重开串口）后 1 KB 帧只要 **17.2 s**，`loady` 的 size/CRC 全对。
- 排查口径：按 128 B/块约 17 ms 或 1 KB/块 > 20 ms 即说明 latency timer 又回到了 16 ms。
