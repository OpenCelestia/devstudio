"""Serial console commands for AOS boards: login, reboot, arbitrary command.

The debug UART console (CONFIG_FW_RUNTIME_CONSOLE=y) asks for a password once
at boot; after login the AOS CLI accepts commands (reboot, ...). Windows uses
the built-in .NET SerialPort via PowerShell (no pyserial dependency).
"""
from __future__ import annotations

import os
import subprocess
import sys
import time

_BAUD = 115200


def run_serial_cmd(project, argv) -> int:
    options, code = _options(argv)
    if options is None:
        return code
    port = options["port"] or os.environ.get("DEVSTUDIO_SERIAL_PORT", "")
    if not port:
        sys.stdout.write("没有串口。加 --serial COM4 或设 DEVSTUDIO_SERIAL_PORT。未执行。\n")
        return 1
    password = options["password"] or os.environ.get("DEVSTUDIO_SERIAL_PASSWD", "")
    command = options["cmd"]
    echo = _serial_session(port, password, [command] if command else [], options["wait"])
    if echo:
        sys.stdout.write(echo[-3000:] + "\n")
    else:
        sys.stdout.write(
            f"{port} 无输出。板子须已上电且固件带串口控制台（CONFIG_FW_RUNTIME_CONSOLE=y）。\n"
        )
        return 1
    return 0


def _options(argv):
    options = {"port": "", "password": "", "cmd": "reboot", "wait": 8}
    args = list(argv)
    while args:
        item = args.pop(0)
        if item == "--serial" and args:
            options["port"] = args.pop(0)
        elif item == "--password" and args:
            options["password"] = args.pop(0)
        elif item == "--cmd" and args:
            options["cmd"] = args.pop(0)
        elif item == "--wait" and args:
            try:
                options["wait"] = int(args.pop(0))
            except ValueError:
                options["wait"] = 8
        else:
            sys.stdout.write(
                "用法：devstudio device serial --serial COM4 [--password 密码] [--cmd 命令] [--wait 秒]\n"
                "密码默认从 DEVSTUDIO_SERIAL_PASSWD 读取；空密码时跳过登录。\n"
            )
            return None, 2
    return options, 0


def _serial_session(port, password, commands, wait_each):
    if sys.platform == "win32":
        script = _ps_script(port, password, commands, wait_each)
        try:
            completed = subprocess.run(
                ["powershell.exe", "-NoProfile", "-Command", script],
                check=False, capture_output=True,
                timeout=30 + wait_each * max(1, len(commands)),
            )
            out = (completed.stdout or b"").decode("utf-8", errors="replace")
            err = (completed.stderr or b"").decode("utf-8", errors="replace")
            return out + err
        except (OSError, subprocess.TimeoutExpired) as exc:
            sys.stdout.write(f"[serial] {port} 失败：{exc}\n")
            return ""
    try:
        import serial  # type: ignore
    except ImportError:
        sys.stdout.write("[serial] 需要 pyserial。未执行。\n")
        return ""
    try:
        with serial.Serial(port, _BAUD, timeout=1) as ser:
            ser.write(b"\r")
            time.sleep(0.4)
            echo = ser.read(4096).decode("utf-8", errors="replace")
            if password:
                ser.write((password + "\r").encode())
                time.sleep(0.8)
                echo += ser.read(4096).decode("utf-8", errors="replace")
            for cmd in commands:
                ser.write((cmd + "\r").encode())
                deadline = time.time() + wait_each
                while time.time() < deadline:
                    chunk = ser.read(256)
                    if chunk:
                        echo += chunk.decode("utf-8", errors="replace")
                    time.sleep(0.05)
            return echo
    except Exception as exc:  # noqa: BLE001
        sys.stdout.write(f"[serial] {port} 失败：{exc}\n")
        return ""


def _ps_script(port, password, commands, wait_each):
    cr = "\r"
    parts = [
        "$p = New-Object System.IO.Ports.SerialPort(" + repr(port) + f",{_BAUD},'None',8,'One');",
        "$p.ReadTimeout=100;$p.DtrEnable=$true;$p.RtsEnable=$true;$p.Open();",
        "$sb=New-Object System.Text.StringBuilder;",
        "$p.Write(\"`r\");Start-Sleep -m 400;",
        "$c=$p.ReadExisting();if($c){[void]$sb.Append($c)};",
    ]
    if password:
        parts.append("$p.Write(" + repr(password + cr) + ");Start-Sleep -m 900;")
        parts.append("$c=$p.ReadExisting();if($c){[void]$sb.Append($c)};")
    for cmd in commands:
        parts.append("$p.Write(" + repr(cmd + cr) + ");")
        parts.append(
            f"$sw=[Diagnostics.Stopwatch]::StartNew();"
            f"while($sw.Elapsed.TotalSeconds -lt {wait_each}){{"
        )
        parts.append("$c=$p.ReadExisting();if($c){[void]$sb.Append($c)};Start-Sleep -m 100}")
    parts.append("$p.Close();$sb.ToString()")
    return "".join(parts)
