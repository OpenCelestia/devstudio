"""lrzsz-compatible YMODEM/XMODEM send/receive over stdin/stdout (Windows).

Installed as two console scripts (see pyproject.toml):

    sb  YMODEM send   (stdin/stdout bridged to a serial port by the caller)
    rb  YMODEM receive

The Anyka MCP launches, for example:  sb -q --ymodem -b <file>
so the argv accepted here mirrors lrzsz.  Backed by the pure-Python `ymodem`
package; ZMODEM (sz/rz) is not implemented by it and is not provided.
sx/rx are not shipped: `ymodem` 1.5.3 never opens the output stream for an
XMODEM receive (no filename header), so every XMODEM receive fails.

Protocol bytes go to stdout / come from stdin -- never print to stdout.
Diagnostics go to stderr.
"""

import logging
import os
import queue
import sys
import threading
import time

from ymodem.Protocol import ProtocolType
from ymodem.Socket import ModemSocket

if os.environ.get("SB_SHIM_DEBUG"):
    logging.basicConfig(level=logging.DEBUG, stream=sys.stderr,
                        format="[%(levelname)s] %(message)s")

_q: "queue.Queue" = queue.Queue()
_pumped = False


def _pump() -> None:
    stdin = getattr(sys.stdin, "buffer", sys.stdin)
    while True:
        ch = stdin.read(1)
        if not ch:
            _q.put(None)
            return
        _q.put(ch)


def _ensure_pump() -> None:
    global _pumped
    if not _pumped:
        _pumped = True
        threading.Thread(target=_pump, daemon=True).start()


def read(size: int, timeout: float = 1) -> "bytes | None":
    deadline = time.monotonic() + (timeout or 1.0)
    buf = bytearray()
    while len(buf) < size:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            ch = _q.get(timeout=remaining)
        except queue.Empty:
            break
        if ch is None:
            raise EOFError("stdin closed")
        buf += ch
    return bytes(buf) if buf else None


def write(data, timeout: float = 1) -> None:
    out = getattr(sys.stdout, "buffer", sys.stdout)
    out.write(bytes(data))
    out.flush()


def _is_xmodem(argv: "list[str]") -> bool:
    exe = os.path.basename(sys.argv[0]).lower()
    if exe.startswith(("sx", "rx")):
        return True
    return any(a in ("-x", "--xmodem") for a in argv)


def _make_modem(argv: "list[str]") -> ModemSocket:
    proto = ProtocolType.XMODEM if _is_xmodem(argv) else ProtocolType.YMODEM
    # 1024-byte data frames (STX). YMODEM is stop-and-wait, so every block costs
    # one host<->board round trip: at the FTDI default 16 ms latency timer a
    # 128-byte frame runs at ~16.8 ms/block (950,976 B -> 124.9 s), while 1 KB
    # frames put 8x the payload in the same round trip. U-Boot's xyzModem
    # accepts STX headers and data frames in both XMODEM and YMODEM modes.
    packet_size = 128 if proto == ProtocolType.XMODEM else 1024
    return ModemSocket(read, write, protocol_type=proto, packet_size=packet_size)


def _parse_file(argv: "list[str]") -> "str | None":
    # lrzsz: sb -q --ymodem -b <file>   (-b = batch flag, no argument)
    for i, arg in enumerate(argv):
        if arg in ("-b", "--batch") and i + 1 < len(argv):
            return argv[i + 1]
    for arg in reversed(argv):
        if not arg.startswith("-"):
            return arg
    return None


def _recv_dir(argv: "list[str]") -> str:
    # --out DIR / first positional arg > $YMODEM_RECV_DIR > ~/.anyka-mcp/recv
    for i, arg in enumerate(argv):
        if arg in ("--out", "-o") and i + 1 < len(argv):
            path = argv[i + 1]
            break
    else:
        positional = [a for a in argv if not a.startswith("-")]
        path = positional[0] if positional else (
            os.environ.get("YMODEM_RECV_DIR")
            or os.path.expanduser(os.path.join("~", ".anyka-mcp", "recv")))
    return os.path.abspath(path)


def _finish(ok: bool) -> None:
    try:
        sys.stdout.buffer.flush()
    except Exception:
        pass
    # os._exit: the daemon reader thread is still blocked on stdin and
    # interpreter shutdown raced with the closed pipe (0xC0000005).
    os._exit(0 if ok else 1)


def send_main() -> int:
    argv = sys.argv[1:]
    path = _parse_file(argv)
    if not path:
        print("sb-shim: no file argument", file=sys.stderr)
        return 2
    _ensure_pump()
    modem = _make_modem(argv)
    ok = False
    try:
        ok = bool(modem.send([path]))
    except Exception as exc:
        print(f"sb-shim: send failed: {exc}", file=sys.stderr)
    # YMODEM batch terminator: if the receiver did not accept the empty-header
    # end-of-batch frame it keeps polling for the next file header and never
    # prints its completion line (observed with U-Boot loady at 460800).
    # CAN CAN CAN forces the session closed; if the batch already ended the
    # receiver ignores these bytes.
    try:
        sys.stdout.buffer.write(b"\x18\x18\x18")
        sys.stdout.buffer.flush()
    except Exception:
        pass
    time.sleep(1.0)  # let the bridge forward the CANs and the peer react
    _finish(ok)


def recv_main() -> int:
    argv = sys.argv[1:]
    outdir = _recv_dir(argv)
    try:
        os.makedirs(outdir, exist_ok=True)
    except OSError as exc:
        print(f"rb-shim: cannot create {outdir}: {exc}", file=sys.stderr)
        return 2
    _ensure_pump()
    modem = _make_modem(argv)
    ok = False
    try:
        ok = bool(modem.recv(outdir))
    except Exception as exc:
        print(f"rb-shim: receive failed: {exc}", file=sys.stderr)
    time.sleep(0.2)  # let the final ACK leave the pipe before we exit
    print(f"rb-shim: files in {outdir}", file=sys.stderr)
    _finish(ok)


if __name__ == "__main__":
    os._exit(send_main())
