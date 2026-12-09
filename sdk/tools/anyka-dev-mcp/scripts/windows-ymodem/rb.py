#!/usr/bin/env python
"""YMODEM **receive** entry point (lrzsz-compatible Windows shim).

Usage (stdin/stdout must be bridged to the serial port):

    python rb.py --out <dir>

Equivalent console script after `pip install .`: rb.exe

Requires: pip install ymodem   (pure-Python YMODEM implementation)
"""

import sys

from sb_shim import recv_main

if __name__ == "__main__":
    sys.exit(recv_main())
