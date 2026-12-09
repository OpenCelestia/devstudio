#!/usr/bin/env python
"""Minimal zero-dependency TFTP server (RFC 1350) for U-Boot tftpboot.

Pure standard library on purpose: lives in the skill's scripts/ directory and
does not depend on tftpy, so an MCP/venv reinstall can never break it.

Usage:
    python tftp_serve.py [root_dir] [bind_ip] [port]
Defaults: root_dir = cwd, bind_ip = 0.0.0.0, port = 69

U-Boot side (adjust to your subnet):
    setenv ipaddr <board_ip>
    setenv netmask <mask>
    setenv serverip <this host ip>
    ping <this host ip>
    tftpboot 0x81000000 <filename>

Supports RRQ (read) only, which is all `tftpboot` needs. `blksize`, `timeout`
and `tsize` options are negotiated (OACK); `windowsize` and other options are
ignored. WRQ (upload) is rejected.
"""

import argparse
import os
import socket
import struct
import sys
import threading
import time

OP_RRQ, OP_WRQ, OP_DATA, OP_ACK, OP_ERROR, OP_OACK = 1, 2, 3, 4, 5, 6
ERR_NOT_FOUND, ERR_ACCESS, ERR_ILLEGAL, ERR_UNKNOWN_TID = 1, 2, 4, 5

DEFAULT_BLKSIZE = 512
MAX_BLKSIZE = 65464
DEFAULT_TIMEOUT = 3.0


def log(msg):
    print("[%s] %s" % (time.strftime("%H:%M:%S"), msg), flush=True)


def parse_strings(payload):
    """Split a TFTP string list (name\\0value\\0...) into strings."""
    parts = payload.split(b"\0")
    if parts and parts[-1] == b"":
        parts = parts[:-1]
    return [p.decode("latin-1") for p in parts]


def pack_error(sock, peer, code, msg):
    sock.sendto(struct.pack("!HH", OP_ERROR, code) + msg.encode("latin-1") + b"\0", peer)


def safe_path(root, name):
    """Resolve a client-supplied name inside root; None if it escapes root."""
    name = name.replace("\\", "/").lstrip("/")
    root_r = os.path.realpath(root)
    path = os.path.realpath(os.path.join(root_r, name))
    if path != root_r and not path.startswith(root_r + os.sep):
        return None
    return path


def send_and_wait_ack(sock, packet, block, timeout, retries):
    """Send one DATA/OACK packet and wait for the ACK of `block`.

    Retransmits only on timeout (never on a duplicate ACK), up to `retries`.
    Returns True on success, False on error/timeout.
    """
    deadline = time.time() + timeout * (retries + 2)
    for _ in range(retries + 1):
        sock.sendto(packet, sock.getpeername())
        while True:
            try:
                data, _addr = sock.recvfrom(2048)
            except socket.timeout:
                break  # retransmit
            except OSError:
                return False
            if len(data) < 4:
                continue
            op = struct.unpack("!H", data[:2])[0]
            if op == OP_ERROR:
                return False
            if op != OP_ACK:
                continue
            ack = struct.unpack("!H", data[2:4])[0]
            if ack == block:
                return True
            # Duplicate/old ACK: ignore, keep waiting (Sorcerer's Apprentice).
            if time.time() > deadline:
                return False
    return False


def transfer(root, bind_ip, peer, filename, opts, label):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.bind((bind_ip, 0))
        sock.connect(peer)  # only accept packets from this client TID
        log("%s RRQ %r" % (label, filename))

        path = safe_path(root, filename)
        if path is None:
            log("%s ACCESS VIOLATION %r" % (label, filename))
            pack_error(sock, peer, ERR_ACCESS, "access violation")
            return
        if not os.path.isfile(path):
            log("%s NOT FOUND %r" % (label, filename))
            pack_error(sock, peer, ERR_NOT_FOUND, "file not found")
            return

        size = os.path.getsize(path)
        blksize = DEFAULT_BLKSIZE
        timeout = DEFAULT_TIMEOUT
        oack = []

        for opt, val in opts:
            key = opt.lower()
            if key == "blksize":
                try:
                    want = int(val)
                except ValueError:
                    continue
                blksize = max(8, min(MAX_BLKSIZE, want))
                oack.append(b"blksize\0" + str(blksize).encode() + b"\0")
            elif key == "timeout":
                try:
                    want = int(val)
                except ValueError:
                    continue
                timeout = float(max(1, min(255, want)))
                oack.append(b"timeout\0" + str(int(timeout)).encode() + b"\0")
            elif key == "tsize":
                oack.append(b"tsize\0" + str(size).encode() + b"\0")

        sock.settimeout(timeout)

        if oack:
            packet = struct.pack("!H", OP_OACK)
            for item in oack:
                packet += item
            if not send_and_wait_ack(sock, packet, 0, timeout, 5):
                log("%s OACK not acknowledged" % label)
                return

        started = time.time()
        sent = 0
        block = 1
        with open(path, "rb") as f:
            while True:
                chunk = f.read(blksize)
                packet = struct.pack("!HH", OP_DATA, block & 0xFFFF) + chunk
                if not send_and_wait_ack(sock, packet, block, timeout, 5):
                    log("%s transfer aborted at block %d (%d/%d B)" % (label, block, sent, size))
                    return
                sent += len(chunk)
                if len(chunk) < blksize:
                    break
                block = (block + 1) & 0xFFFF
                if block == 0:
                    block = 1  # block number wrap (files >32 MB at 512 B)

        elapsed = max(time.time() - started, 1e-6)
        log("%s DONE %s %d B in %.1fs (%.1f KB/s)" % (
            label, filename, sent, elapsed, sent / 1024.0 / elapsed))
    except OSError as exc:
        log("%s ERROR %s" % (label, exc))
    finally:
        sock.close()


def main():
    ap = argparse.ArgumentParser(description="Zero-dependency TFTP server for U-Boot tftpboot")
    ap.add_argument("root", nargs="?", default=".", help="directory to serve")
    ap.add_argument("bind", nargs="?", default="0.0.0.0", help="bind address")
    ap.add_argument("port", nargs="?", type=int, default=69, help="UDP port")
    args = ap.parse_args()

    root = os.path.abspath(args.root)
    if not os.path.isdir(root):
        print("error: %r is not a directory" % root, file=sys.stderr)
        return 2

    srv = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((args.bind, args.port))
    log("serving %r on udp %s:%d (Ctrl+C to stop)" % (root, args.bind, args.port))

    try:
        while True:
            data, peer = srv.recvfrom(4096)
            if len(data) < 4:
                continue
            op = struct.unpack("!H", data[:2])[0]
            label = "%s:%d" % (peer[0], peer[1])
            if op == OP_RRQ:
                parts = parse_strings(data[2:])
                if not parts:
                    continue
                filename = parts[0]
                mode = parts[1] if len(parts) > 1 else "octet"
                rest = parts[2:]
                opts = list(zip(rest[0::2], rest[1::2]))
                if mode.lower() == "netascii":
                    log("%s netascii requested, treating as octet" % label)
                t = threading.Thread(target=transfer,
                                     args=(root, args.bind, peer, filename, opts, label),
                                     daemon=True)
                t.start()
            elif op == OP_WRQ:
                pack_error(srv, peer, ERR_ACCESS, "write requests not supported")
            else:
                pack_error(srv, peer, ERR_ILLEGAL, "illegal TFTP operation")
    except KeyboardInterrupt:
        pass
    finally:
        srv.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
