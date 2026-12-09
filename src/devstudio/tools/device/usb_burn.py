"""RTOS firmware push through the vendored usb_burn_cli.

AOS keeps the application inside root.romfs (user.strip.elf). Studio TCP 7777
only offers the file channel, so partition writes go through USB burn mode.

Serial orchestration: with --serial (or DEVSTUDIO_SERIAL_PORT env), a running
AOS board is driven into burn mode automatically — the CLI sends "massboot"
over the debug UART (AOS console), waits for the ROMCODE USB enumeration, then
burns and the vendor CLI's trailing reset boots the new firmware directly.
"""
from __future__ import annotations

import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

from devstudio.root import repo_root
from devstudio.tools.device.firmware import parse_config

_INI_NAME = re.compile(r"^\s*File Name\s*=\s*(\S+)", re.MULTILINE)
_YAML_PRODUCT = re.compile(r"^project:\s*\n\s+name:\s*(\S+)", re.MULTILINE)

APP_PARTITION = "ROOTFS"
APP_FILE = "root.romfs"
_SERIAL_BAUD = 115200
_MASSBOOT_WAIT_SECONDS = 90
_DEVICE_SCAN_EVERY = 3


def run_usb_burn(project: Path, argv: list[str]) -> int:
    options, code = _options(argv)
    if options is None:
        return code
    if options["scan"]:
        binary = _binary()
        if binary is None:
            return 1
        return _spawn(binary, ["--device-scan"])
    product = options["product"] or _product(project)
    if not product:
        sys.stdout.write("没有产品名。加上 --product anypi_mira_dev。未烧录。\n")
        return 1
    os_name = _config_value(project, product, "CONFIG_OS_NAME")
    if os_name != "aos":
        sys.stdout.write(
            f"{product} 的 CONFIG_OS_NAME={os_name or '未读到'}。"
            "这条命令只给 RTOS（aos）。Linux 已启动的板用 devstudio device firmware。未烧录。\n"
        )
        return 1
    assets = _assets(project, product, options["folder"])
    if assets is None:
        return 1
    config = _config_file(assets, options["config"])
    if config is None:
        return 1
    table = {part.name: part for part in parse_config(config)}
    if not table:
        sys.stdout.write(f"分区表没有 download_to_nand：{config}。未烧录。\n")
        return 1
    chosen, code = _choose(options["kind"], table, options["parts"], assets)
    if chosen is None:
        return code
    _print_plan(product, assets, config, options["kind"], chosen)
    if not options["yes"]:
        sys.stdout.write("以上为计划。设备须已在 USB 烧录模式。确认后加 --yes 执行。未烧录。\n")
        return 0
    binary = _binary()
    if binary is None:
        return 1
    serial_port = options["serial"] or os.environ.get("DEVSTUDIO_SERIAL_PORT", "")
    if not _device_present(binary):
        if not serial_port:
            sys.stdout.write(
                "没有 USB 烧录设备。把板子切到烧录模式，或加 --serial COM口（DEVSTUDIO_SERIAL_PORT）"
                "由串口发 massboot 自动进入。未烧录。\n"
            )
            return 1
        sys.stdout.write(f"没有 USB 烧录设备，走串口编排：{serial_port} 发 massboot 自动进入烧录模式。\n")
        if not _serial_massboot(serial_port, binary):
            sys.stdout.write("串口 massboot 后仍未枚举出烧录设备。未烧录。\n")
            return 1
        if options["kind"] != "full":
            sys.stdout.write(
                "massboot 已整片擦除 flash，分区烧没有意义——本次自动改按 full 整片烧。\n"
            )
            options["kind"] = "full"
            chosen, _ = _choose("full", table, [], assets)
            if chosen is None:
                return 1
            _print_plan(product, assets, config, "full", chosen)
    args = ["-c", str(config), "-a", str(assets)]
    if options["kind"] != "full":
        for name, filename in chosen:
            args.extend(["-p", f"{name}:{filename}"])
    if options["device"]:
        args.extend(["-d", options["device"]])
    if options["no_reset"]:
        args.append("--no-reset")
    return _spawn(binary, args)


def _options(argv: list[str]) -> tuple[dict | None, int]:
    options = {
        "kind": "",
        "product": "",
        "folder": None,
        "config": "",
        "parts": [],
        "device": "",
        "yes": False,
        "scan": False,
        "no_reset": False,
        "serial": "",
    }
    args = list(argv)
    while args:
        item = args.pop(0)
        if item == "--kind" and args:
            options["kind"] = args.pop(0)
        elif item == "--product" and args:
            options["product"] = args.pop(0)
        elif item == "--dir" and args:
            options["folder"] = Path(args.pop(0))
        elif item == "--config" and args:
            options["config"] = args.pop(0)
        elif item == "--parts" and args:
            options["parts"] = [name for name in args.pop(0).split(",") if name]
        elif item == "--device" and args:
            options["device"] = args.pop(0)
        elif item == "--serial" and args:
            options["serial"] = args.pop(0)
        elif item == "--yes":
            options["yes"] = True
        elif item == "--scan":
            options["scan"] = True
        elif item == "--no-reset":
            options["no_reset"] = True
        else:
            sys.stderr.write(
                "用法：devstudio device burn --product 产品 --kind full|part|app "
                "[--dir 目录] [--config 名] [--parts 分区] [--device 路径] "
                "[--serial COM口] [--no-reset] [--yes]\n"
                "      devstudio device burn --scan\n"
            )
            return None, 2
    if options["scan"]:
        return options, 0
    if options["kind"] not in ("full", "part", "app"):
        sys.stdout.write("kind 为 full（整片）、part（指定分区）或 app（ROOTFS 里的应用）。未烧录。\n")
        return None, 2
    return options, 0


def _choose(kind: str, table: dict, requested: list[str], assets: Path) -> tuple[list[tuple[str, str]] | None, int]:
    if kind == "full":
        missing = [f"{part.name}:{part.file}" for part in table.values() if not (assets / part.file).is_file()]
        if missing:
            sys.stdout.write("整片缺少镜像：" + ", ".join(missing) + "。未烧录。\n")
            return None, 1
        return [(part.name, part.file) for part in table.values()], 0
    if kind == "app":
        requested = [APP_PARTITION]
    if not requested:
        names = ", ".join(table)
        sys.stdout.write(f"part 需要 --parts。分区有：{names}。未烧录。\n")
        return None, 1
    chosen: list[tuple[str, str]] = []
    for item in requested:
        name, _, filename = item.partition(":")
        name = name.strip().upper()
        part = table.get(name)
        if part is None:
            sys.stdout.write(f"分区表里没有 {name}。未烧录。\n")
            return None, 1
        filename = filename.strip() or part.file
        path = Path(filename)
        if not path.is_file():
            path = assets / filename
        if not path.is_file():
            sys.stdout.write(f"缺少 {name} 的镜像 {filename}。未烧录。\n")
            return None, 1
        chosen.append((name, str(path)))
    return chosen, 0


def _print_plan(product: str, assets: Path, config: Path, kind: str, chosen: list[tuple[str, str]]) -> None:
    label = {"full": "整片固件", "part": "部分分区", "app": "应用（root.romfs 内的 user.strip.elf）"}[kind]
    sys.stdout.write(f"RTOS {product}：{label}\n")
    sys.stdout.write(f"分区表：{config}\n")
    sys.stdout.write(f"资源目录：{assets}\n")
    if kind == "full":
        sys.stdout.write("整片擦除后按分区表烧录，含 SPL/ENV/UBOOT。\n")
    if kind == "app":
        sys.stdout.write("AOS 应用打进 root.romfs，没有单独的应用目录可推。本次只写 ROOTFS。\n")
    for name, filename in chosen:
        sys.stdout.write(f"  {name:<8} {filename}\n")
    sys.stdout.write(
        "AOS 快启不进 U-Boot，没有 scsi_upgrade。"
        "运行中的板在串口执行 massboot（会先擦除 flash，并枚举 USB 大容量设备）。"
        "发这个命令前，芯片的 USB 口（不是调试串口 CH340）必须已经接到这台电脑。"
        "枚举成功后再加 --yes。\n"
    )


def _spawn(binary: Path, args: list[str]) -> int:
    command = [str(binary), *args]
    sys.stdout.write("执行：" + " ".join(command) + "\n")
    completed = subprocess.run(command, check=False)
    if completed.returncode == 0:
        sys.stdout.write("usb_burn_cli 完成。重启后的界面须人确认。\n")
    else:
        sys.stdout.write(f"usb_burn_cli 退出 {completed.returncode}。未确认烧录成功。\n")
    return completed.returncode


def _device_present(binary: Path) -> bool:
    completed = subprocess.run(
        [str(binary), "--device-scan"], check=False,
        capture_output=True, text=True, timeout=60,
    )
    return bool(re.search(r"ROMCODE|UPGRADE", completed.stdout + completed.stderr))


def _serial_massboot(serial_port: str, binary: Path) -> bool:
    """Drive a running AOS board into USB burn mode over the debug UART.

    Sends "massboot" through the AOS console (the firmware erases flash, then
    enumerates as a USB mass-storage device) and polls the usb_burn_cli scan
    until the ROMCODE device shows up.
    """
    sys.stdout.write(f"[serial] {serial_port}@{_SERIAL_BAUD} 发送 massboot（板子会先擦 flash）...\n")
    echo = _serial_command(serial_port, "massboot")
    if echo:
        sys.stdout.write("[serial] 控制台回显（截尾）：\n" + echo[-800:] + "\n")
    deadline = time.time() + _MASSBOOT_WAIT_SECONDS
    while time.time() < deadline:
        if _device_present(binary):
            sys.stdout.write("[serial] ROMCODE 设备已枚举，继续烧录。\n")
            return True
        time.sleep(_DEVICE_SCAN_EVERY)
    return False


def _serial_command(port: str, command: str) -> str:
    """Send one console line and collect the echo. Windows uses the built-in
    .NET SerialPort via PowerShell (no pyserial dependency); elsewhere try
    pyserial and fail with a hint when it is missing."""
    if sys.platform == "win32":
        script = (
            "$p = New-Object System.IO.Ports.SerialPort("
            f"'{port}',{_SERIAL_BAUD},'None',8,'One');"
            "$p.ReadTimeout=200;$p.NewLine=\"`r`n\";$p.DtrEnable=$true;$p.RtsEnable=$true;$p.Open();"
            "$p.Write(\"`r\");Start-Sleep -m 300;"
            f"$p.Write(\"{command}`r\");"
            "$sw=[Diagnostics.Stopwatch]::StartNew();$sb=New-Object System.Text.StringBuilder;"
            "while($sw.Elapsed.TotalSeconds -lt 8){$c=$p.ReadExisting();if($c){[void]$sb.Append($c)};Start-Sleep -m 100};"
            "$p.Close();$sb.ToString()"
        )
        try:
            completed = subprocess.run(
                ["powershell.exe", "-NoProfile", "-Command", script],
                check=False, capture_output=True, text=True, timeout=30,
            )
            return completed.stdout
        except (OSError, subprocess.TimeoutExpired) as exc:
            sys.stdout.write(f"[serial] 打开 {port} 失败：{exc}\n")
            return ""
    try:
        import serial  # type: ignore
    except ImportError:
        sys.stdout.write("[serial] 需要 pyserial（pip install pyserial）。未发送。\n")
        return ""
    try:
        with serial.Serial(port, _SERIAL_BAUD, timeout=1) as ser:
            ser.write(b"\r")
            time.sleep(0.3)
            ser.write((command + "\r").encode())
            echo = b""
            deadline = time.time() + 8
            while time.time() < deadline:
                chunk = ser.read(256)
                if chunk:
                    echo += chunk
            return echo.decode("utf-8", errors="replace")
    except Exception as exc:  # noqa: BLE001 - report any serial failure
        sys.stdout.write(f"[serial] {port} 失败：{exc}\n")
        return ""


def _product(project: Path) -> str:
    path = project / "devstudio.yaml"
    if not path.is_file():
        return ""
    match = _YAML_PRODUCT.search(path.read_text(encoding="utf-8", errors="replace"))
    return match.group(1) if match else ""


def _config_value(project: Path, product: str, key: str) -> str:
    path = project / "project" / product / "config.mk"
    if not path.is_file():
        return ""
    text = path.read_text(encoding="utf-8", errors="replace")
    found = re.search(rf"^{re.escape(key)}\s*=\s*(\S+)", text, re.MULTILINE)
    return found.group(1) if found else ""


def _assets(project: Path, product: str, explicit: Path | None) -> Path | None:
    if explicit is not None:
        folder = explicit if explicit.is_absolute() else project / explicit
        if not folder.is_dir():
            sys.stdout.write(f"资源目录不存在：{folder}。未烧录。\n")
            return None
        return folder
    built = project / "out" / product / "burntool"
    if (built / "burn.ini").is_file():
        return built
    soc = _config_value(project, product, "CONFIG_SOC_PLATFORM")
    version = _config_value(project, product, "CONFIG_SOC_SDK_VERSION")
    board = _config_value(project, product, "CONFIG_BOARD")
    overlay = project / "project" / product / "system" / soc / version / "board" / board / "tools" / "burntool"
    if (overlay / "burn.ini").is_file():
        sys.stdout.write(f"还没有 out/{product}/burntool，改用板级表 {overlay}。里面的镜像不一定是这次编译的。\n")
        return overlay
    sys.stdout.write(f"没有 out/{product}/burntool，也没有板级 burn.ini。先打包。未烧录。\n")
    return None


def _config_file(assets: Path, requested: str) -> Path | None:
    if requested:
        path = Path(requested)
        if not path.is_file():
            path = assets / requested
        if not path.is_file():
            sys.stdout.write(f"找不到烧录配置 {requested}。未烧录。\n")
            return None
        return path
    ini = assets / "burn.ini"
    if not ini.is_file():
        sys.stdout.write(f"{assets} 没有 burn.ini。用 --config 指定。未烧录。\n")
        return None
    match = _INI_NAME.search(ini.read_text(encoding="utf-8", errors="replace"))
    if not match:
        sys.stdout.write(f"{ini} 没有 File Name。未烧录。\n")
        return None
    path = assets / match.group(1)
    if not path.is_file():
        sys.stdout.write(f"burn.ini 指向的 {path.name} 不在资源目录。未烧录。\n")
        return None
    return path


def _binary() -> Path | None:
    name = "usb_burn_cli.exe" if sys.platform == "win32" else "usb_burn_cli"
    folder = "windows"
    if sys.platform != "win32":
        machine = platform.machine().lower()
        folder = "rpi" if machine.startswith(("arm", "aarch64")) else "linux"
    path = repo_root() / "sdk" / "tools" / "usb_burn_cli" / "bin" / folder / name
    if not path.is_file():
        _extract(path.parent)
    if not path.is_file():
        sys.stdout.write(f"没有 usb_burn_cli：{path}。未烧录。\n")
        return None
    return _local_copy(path)


def _local_copy(path: Path) -> Path:
    """Windows refuses CreateProcess from a UNC/SMB repo path (WinError 5):
    copy the vendored binary to a local temp dir and run that instead."""
    try:
        resolved = path.resolve()
    except OSError:
        return path
    if sys.platform != "win32" or not str(resolved).startswith("\\\\"):
        return resolved
    local = Path(tempfile.gettempdir()) / "devstudio-usb-burn-cli" / path.name
    local.parent.mkdir(parents=True, exist_ok=True)
    if not local.is_file() or local.stat().st_size != path.stat().st_size:
        shutil.copyfile(path, local)
    return local


def _extract(folder: Path) -> None:
    root = repo_root() / "sdk" / "tools" / "usb_burn_cli"
    archive = next(root.glob("usb_burn_cli-*.zip"), None)
    if archive is None:
        return
    with zipfile.ZipFile(archive) as outer:
        wheel_name = next(name for name in outer.namelist() if name.endswith(".whl"))
        wheel_bytes = outer.read(wheel_name)
    import io

    with zipfile.ZipFile(io.BytesIO(wheel_bytes)) as wheel:
        for name in wheel.namelist():
            if "/bin/" not in name or name.endswith("/"):
                continue
            target = root / "bin" / Path(name).relative_to("usb_burn_cli/bin")
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.is_file():
                target.write_bytes(wheel.read(name))
    del folder
