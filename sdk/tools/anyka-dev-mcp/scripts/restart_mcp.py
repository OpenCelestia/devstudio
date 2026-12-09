#!/usr/bin/env python3
"""Restart anyka-dev-mcp; ensure the FTDI latency timer is 1 ms before the port reopens.

The FTDI driver reads `LatencyTimer` when the port is opened, so the value is
checked (and written when needed) *before* `start` -- one restart is enough.

Sequence:

  1. check/fix the FTDI latency timer for every serial port in
     uart_config.json (plus --port when it is not listed there); read needs no
     elevation, writing HKLM does -- if it cannot be written the script says so
     and keeps going;
  2. stop the services;
  3. wait until 8765 / 8766 and every relay + burn port are released (stop is
     asynchronous; starting too early fails on a held port);
  4. start (retrying once);
  5. wait until uart-log answers and the serial port reports connected.

Multi-port layouts are read from ~/.anyka-mcp/uart_config.json: every COM port
there gets its latency timer checked/fixed in one pass, relay ports = base +
index, burn ports = base + index; no port numbers are hard-coded.

It must run inside the anyka-dev-mcp venv (it needs the `mcp` client). The
script enforces that itself: started under any other interpreter it re-execs
under the venv python, so `python restart_mcp.py --port COM8` works without
activating the venv first. If the venv python is missing or cannot import the
client, it exits 7 before the services are touched (previously the ImportError
was swallowed and misreported as "serial not connected"). `--dry-run` needs no
client library and still works.

Note: a process restart always drops raw-TCP client sockets; terminals need to
reconnect (auto-reconnect in WindTerm/putty).
"""

from __future__ import annotations

import __main__
import argparse
import json
import os
import pathlib
import socket
import subprocess
import sys
import time

DEFAULT_BASE_RELAY = 8771
DEFAULT_BASE_BURN = 8781
SERVICE_PORTS = (8765, 8766)  # scsi-upgrade (burn), uart-log (SSE)
FTDI_ENUM_KEY = r"SYSTEM\CurrentControlSet\Enum\FTDIBUS"


def venv_bin_dir() -> pathlib.Path:
    home = pathlib.Path.home()
    return home / ".anyka-dev-mcp-venv" / ("Scripts" if os.name == "nt" else "bin")


def launcher_path() -> pathlib.Path:
    return venv_bin_dir() / ("anyka-dev-mcp.exe" if os.name == "nt" else "anyka-dev-mcp")


def venv_python() -> pathlib.Path:
    return venv_bin_dir() / ("python.exe" if os.name == "nt" else "python")


def script_path() -> pathlib.Path:
    return pathlib.Path(getattr(__main__, "__file__", __file__)).resolve()


def _same_file(a: pathlib.Path, b: pathlib.Path) -> bool:
    try:
        return (os.path.normcase(str(a.resolve()))
                == os.path.normcase(str(b.resolve())))
    except OSError:
        return False


def reexec_in_venv() -> "int | None":
    """Switch to the venv python and return its exit code.

    The `mcp` client lives in the skill venv, not in whatever interpreter the
    caller happened to use, so the script must not run on the caller's Python.
    Returns None when already running under the venv python (or when the switch
    is impossible -- the dependency check below then reports the real problem).
    """
    target = venv_python()
    if _same_file(pathlib.Path(sys.executable), target) or not target.is_file():
        return None
    print(f"[restart_mcp] re-running under venv python: {target}", file=sys.stderr)
    argv = [str(target), str(script_path()), *sys.argv[1:]]
    if os.name == "nt":
        # os.execv on Windows spawns detached and exits 0, losing output and
        # the exit code; a child process with inherited stdio keeps both.
        try:
            return subprocess.call(argv)
        except OSError:
            return None
    try:
        os.execv(argv[0], argv)  # replaces this process; POSIX only
    except OSError:
        return None
    return None  # pragma: no cover - os.execv never returns on success


def _decode(raw: "bytes | None") -> str:
    """Console output is UTF-8 on Linux and GBK on Chinese Windows."""
    data = raw or b""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("gbk", "replace")


def run_launcher(exe: pathlib.Path, action: str, timeout: float = 90.0) -> tuple[int, str]:
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    # The services inherit this environment. Put the venv's Scripts/bin first so
    # helpers such as sb.exe (YMODEM sender) are found even when the shell that
    # invoked this script does not have them on PATH.
    env["PATH"] = str(exe.parent) + os.pathsep + env.get("PATH", "")
    try:
        proc = subprocess.run([str(exe), action], capture_output=True,
                              timeout=timeout, env=env)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, f"{action} failed: {exc}"
    return proc.returncode, (_decode(proc.stdout) + _decode(proc.stderr)).strip()


# ---------------------------------------------------------------------------
# FTDI latency timer (Windows)
# ---------------------------------------------------------------------------

def find_ftdi_ports() -> "list[tuple[str, str, int | None]]":
    """Return [(COMx, registry key path, LatencyTimer)] for every FTDI port."""
    if os.name != "nt":
        return []
    import winreg

    found: "list[tuple[str, str, int | None]]" = []
    try:
        root = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, FTDI_ENUM_KEY)
    except OSError:
        return []
    with root:
        idx = 0
        while True:
            try:
                instance = winreg.EnumKey(root, idx)
            except OSError:
                break
            idx += 1
            # Each instance has one or more interface subkeys (0000, 0001, ...).
            try:
                inst_key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                          FTDI_ENUM_KEY + "\\" + instance)
            except OSError:
                continue
            with inst_key:
                sub, sub_idx = None, 0
                while True:
                    try:
                        sub = winreg.EnumKey(inst_key, sub_idx)
                    except OSError:
                        break
                    sub_idx += 1
                    path = f"{FTDI_ENUM_KEY}\\{instance}\\{sub}\\Device Parameters"
                    try:
                        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as k:
                            port_name, _ = winreg.QueryValueEx(k, "PortName")
                            try:
                                latency, _ = winreg.QueryValueEx(k, "LatencyTimer")
                            except OSError:
                                latency = None
                    except OSError:
                        continue
                    found.append((str(port_name), path, latency))
    return found


def ensure_ftdi_latency(port_name: str, latency_ms: int, dry_run: bool = False) -> str:
    """Make sure the FTDI latency timer for `port_name` is `latency_ms`.

    Returns one of: "ok", "would-fix", "fixed", "needs-admin", "no-ftdi",
    "not-windows".
    """
    if os.name != "nt":
        return "not-windows"
    if not port_name:
        return "no-ftdi"

    entries = [e for e in find_ftdi_ports() if e[0].upper() == port_name.upper()]
    if not entries:
        return "no-ftdi"

    status = "ok"
    for com, path, current in entries:
        if current is not None and int(current) == latency_ms:
            print(f"      {com}: {current} ms already - ok")
            continue
        before = "unset (driver default 16)" if current is None else f"{current} ms"
        if dry_run:
            print(f"      {com}: {before} -> would set {latency_ms} ms (dry-run)")
            status = "would-fix"
            continue
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path, 0,
                                winreg.KEY_SET_VALUE) as k:
                winreg.SetValueEx(k, "LatencyTimer", 0, winreg.REG_DWORD, latency_ms)
        except PermissionError:
            print(f"      {com}: {before} -> cannot write (need elevated shell)")
            status = "needs-admin"
            continue
        print(f"      {com}: {before} -> {latency_ms} ms")
        status = "fixed"
    return status


# ---------------------------------------------------------------------------
# Service lifecycle
# ---------------------------------------------------------------------------

def load_layout() -> "tuple[list[str], list[int], list[int]]":
    """Return (serial ports, relay ports, burn ports) from uart_config.json."""
    path = pathlib.Path.home() / ".anyka-mcp" / "uart_config.json"
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [], [DEFAULT_BASE_RELAY], [DEFAULT_BASE_BURN]

    entries = [e for e in (cfg.get("serial_ports") or []) if e.get("port")]
    if not entries:
        serial = cfg.get("serial") or {}
        entries = [serial] if serial.get("port") else []

    relay_cfg = cfg.get("tcp_relay") or {}
    base_relay = int(relay_cfg.get("port") or DEFAULT_BASE_RELAY)
    base_burn = int(cfg.get("burn_port") or DEFAULT_BASE_BURN)

    ports, relays, burns = [], [], []
    for idx, entry in enumerate(entries):
        ports.append(str(entry["port"]))
        relays.append(base_relay + idx)
        burn = int(entry.get("burn_port") or 0)
        if entry.get("burn_enabled", True) and (burn > 0 or base_burn > 0):
            burns.append(burn if burn > 0 else base_burn + idx)

    if not ports:
        return [], [base_relay], [base_burn]
    return ports, relays, burns


def port_open(port: int, timeout: float = 0.3) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        return s.connect_ex(("127.0.0.1", port)) == 0


def wait_ports_released(ports: "list[int]", deadline: float) -> "list[int]":
    """Return the ports that are still listening at the deadline."""
    while time.monotonic() < deadline:
        still = [p for p in ports if port_open(p)]
        if not still:
            return []
        time.sleep(0.3)
    return [p for p in ports if port_open(p)]


def missing_client_dependency() -> "str | None":
    """Return why the MCP client cannot be imported, or None when it can."""
    try:
        import anyio  # noqa: F401
        from mcp import ClientSession  # noqa: F401
        from mcp.client.sse import sse_client  # noqa: F401
    except ImportError as exc:
        return str(exc) or exc.__class__.__name__
    return None


def report_missing_dependency(missing: str) -> None:
    print(f"missing Python dependency: {missing}", file=sys.stderr)
    print(f"this interpreter cannot import the MCP client: {sys.executable}",
          file=sys.stderr)
    print(f"check that the venv is intact, or re-run with {venv_python()}:",
          file=sys.stderr)
    print(f'  "{venv_python()}" "{script_path()}" --port <COMx>', file=sys.stderr)


def call_tool(url: str, tool: str, args: dict, timeout: float = 15.0):
    import anyio
    from mcp import ClientSession
    from mcp.client.sse import sse_client

    result: dict = {}

    async def _one() -> None:
        with anyio.fail_after(timeout):
            async with sse_client(url) as (r, w):
                async with ClientSession(r, w) as session:
                    await session.initialize()
                    res = await session.call_tool(tool, args)
                    text = "".join(getattr(c, "text", "") for c in res.content)
                    result["text"] = text
                    result["error"] = bool(res.is_error)

    anyio.run(_one)
    try:
        return json.loads(result.get("text") or "{}")
    except ValueError:
        return {"_raw": result.get("text", ""), "_error": result.get("error")}


def wait_uart_ready(url: str, port_name: str, deadline: float) -> "list[dict] | None":
    """Poll serial_status until the wanted port is connected; return all entries."""
    last_err = ""
    while time.monotonic() < deadline:
        try:
            status = call_tool(url, "serial_status", {}, timeout=10.0)
        except ModuleNotFoundError:
            raise  # broken environment, not "serial not connected"
        except Exception as exc:  # SSE not up yet / connection refused
            last_err = str(exc)
            time.sleep(0.5)
            continue
        entries = status.get("ports") or []
        if port_name:
            hit = [e for e in entries
                   if str(e.get("port", "")).lower() == port_name.lower()
                   and e.get("connected")]
        else:
            hit = [e for e in entries if e.get("default") and e.get("connected")]
            hit = hit or [e for e in entries if e.get("connected")]
        if hit:
            return entries
        last_err = "serial not connected"
        time.sleep(0.5)
    if last_err:
        print(f"  last status error: {last_err}", file=sys.stderr)
    return None


def main(argv: "list[str] | None" = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--launcher", default="", help="path to anyka-dev-mcp executable")
    ap.add_argument("--port", default="",
                    help="extra serial port to require, e.g. COM8; its latency timer is "
                         "checked too (all ports in uart_config.json are always checked)")
    ap.add_argument("--latency-ms", type=int, default=1,
                    help="desired FTDI latency timer in ms (default 1; 0 = skip the check)")
    ap.add_argument("--dry-run", action="store_true",
                    help="report the latency timer but do not change or restart anything")
    ap.add_argument("--uart-url", default="http://127.0.0.1:8766/sse")
    ap.add_argument("--timeout", type=float, default=40.0,
                    help="seconds to wait for ports to free and services to become ready")
    args = ap.parse_args(argv)

    exe = pathlib.Path(args.launcher) if args.launcher else launcher_path()
    if not exe.is_file():
        print(f"launcher not found: {exe}\nPass --launcher <path>.", file=sys.stderr)
        return 2

    # Fail before stopping the services: without the mcp client the readiness
    # poll in step 5 could only report a bogus "serial not connected".
    if not args.dry_run:
        missing = missing_client_dependency()
        if missing:
            report_missing_dependency(missing)
            return 7

    t0 = time.monotonic()
    serial_ports, relay_ports, burn_ports = load_layout()
    if serial_ports:
        print(f"layout: serial={', '.join(serial_ports)}  relay={relay_ports}  "
              f"burn={burn_ports}")

    # Every configured port gets checked; --port can add one that is not in the config.
    targets = list(serial_ports)
    if args.port and args.port.upper() not in {p.upper() for p in targets}:
        targets.append(args.port)

    print(f"[1/5] FTDI latency timer ({', '.join(targets) or 'no port'})")
    latency_states: "dict[str, str]" = {}
    if args.latency_ms > 0 and targets:
        for port_name in targets:
            state = ensure_ftdi_latency(port_name, args.latency_ms,
                                        dry_run=args.dry_run)
            latency_states[port_name] = state
            if state == "not-windows":
                print("      not Windows - skipped (Linux: sysfs latency_timer)")
                break
            if state == "no-ftdi":
                print(f"      {port_name} is not an FTDI port - skipped")
    else:
        print("      skipped")

    bad = [p for p, s in latency_states.items() if s == "needs-admin"]

    if args.dry_run:
        print("dry-run: latency report only; services untouched")
        return 6 if bad else 0

    ports = list(SERVICE_PORTS) + relay_ports + burn_ports

    print(f"[2/5] stop  ({exe})")
    rc, out = run_launcher(exe, "stop")
    for line in out.splitlines():
        print(f"      {line}")
    if rc != 0:
        print(f"      stop exited {rc} (continuing; it may already be down)")

    print(f"[3/5] waiting for ports {ports} to be released ...")
    deadline = time.monotonic() + args.timeout
    still = wait_ports_released(ports, deadline)
    if still:
        print(f"      still listening: {still}", file=sys.stderr)
        return 3

    print("[4/5] start")
    rc, out = run_launcher(exe, "start")
    for line in out.splitlines():
        print(f"      {line}")
    if rc != 0:
        # Ports can be released a moment after the first attempt; retry once.
        print(f"      start exited {rc}; retrying once after 2s")
        time.sleep(2.0)
        rc, out = run_launcher(exe, "start")
        for line in out.splitlines():
            print(f"      {line}")
        if rc != 0:
            print("      start failed twice", file=sys.stderr)
            return 4

    print("[5/5] waiting for uart-log to answer ...")
    deadline = time.monotonic() + args.timeout
    try:
        entries = wait_uart_ready(args.uart_url, args.port, deadline)
    except ModuleNotFoundError as exc:
        report_missing_dependency(str(exc))
        return 7
    if entries is None:
        print("      uart-log did not report a connected serial port", file=sys.stderr)
        return 5

    print("")
    print("=== restart summary ===")
    if latency_states:
        print(f"  latency : target {args.latency_ms} ms")
        for port_name, state in latency_states.items():
            print(f"            {port_name} -> {state}")
    else:
        print("  latency : skipped")
    for e in entries:
        if not e.get("connected"):
            print(f"  serial {e.get('port')}: not connected")
            continue
        fwd = e.get("tcp_forward") or {}
        print(f"  serial {e.get('port')}: connected baud={e.get('baudrate')}  "
              f"relay :{fwd.get('port')} running={fwd.get('running')}")
    print(f"  elapsed : {time.monotonic() - t0:.1f}s")
    print("  note    : a process restart drops raw-TCP client sockets;")
    print("            terminals must reconnect (enable auto-reconnect).")

    if bad:
        print("  WARNING: latency timer was not 1 ms and could not be written for "
              f"{', '.join(bad)} -", file=sys.stderr)
        print("           re-run from an elevated shell for 1 ms.", file=sys.stderr)
        return 6
    return 0


if __name__ == "__main__":
    _rc = reexec_in_venv()
    sys.exit(main() if _rc is None else _rc)
