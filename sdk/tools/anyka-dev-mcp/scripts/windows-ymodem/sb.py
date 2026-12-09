#!/usr/bin/env python
"""YMODEM **send** entry point (lrzsz-compatible Windows shim).

Usage (the caller must bridge stdin/stdout to the serial port; never run in an
interactive terminal and never print to stdout):

    python sb.py -q --ymodem -b <file>

Equivalent console script after `pip install .`: sb.exe

Requires: pip install ymodem   (pure-Python YMODEM implementation)
"""

import sys

from sb_shim import send_main

if __name__ == "__main__":
    sys.exit(send_main())
