#!/usr/bin/env python3
"""Send calibration or diagnostic commands (!p1, !p2, !r0..3, !i0/1, !o0/1, !n0/1, !b0..255, !save, !info) to ESP32-C3."""
from __future__ import annotations

import argparse
import fcntl
import glob
import os
import select
import struct
import sys
import termios
import time


def main() -> int:
    parser = argparse.ArgumentParser(description="Send calibration/diagnostic bang commands to ESP32-C3 display.")
    parser.add_argument("--port", default=None, help="Serial port (default: first /dev/cu.usbmodem*)")
    parser.add_argument("commands", nargs="*", default=["!info"], help="Commands such as !info !r0 !i1 !o0 !save")
    args = parser.parse_args()

    port = args.port
    if not port:
        ports = sorted(glob.glob("/dev/cu.usbmodem*"))
        if not ports:
            print("ERROR: No /dev/cu.usbmodem* device found. Connect the display or pass --port.", file=sys.stderr)
            return 1
        port = ports[0]

    fd = os.open(port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    try:
        attrs = termios.tcgetattr(fd)
        attrs[0] = 0
        attrs[1] = 0
        attrs[2] = (
            attrs[2] & ~(termios.PARENB | termios.CSTOPB | termios.CSIZE | termios.CRTSCTS | termios.HUPCL)
        ) | termios.CS8 | termios.CLOCAL | termios.CREAD
        attrs[3] = 0
        termios.tcsetattr(fd, termios.TCSANOW, attrs)
        fcntl.ioctl(fd, 0x8004746C, struct.pack("I", 0x002))  # DTR=1
        fcntl.ioctl(fd, 0x8004746B, struct.pack("I", 0x004))  # RTS=0

        def read_reply(wait: float = 0.35) -> str:
            buf = bytearray()
            deadline = time.time() + wait
            while time.time() < deadline:
                r, _, _ = select.select([fd], [], [], 0.04)
                if r:
                    try:
                        c = os.read(fd, 1024)
                        if c:
                            buf.extend(c)
                            if b"\n" in buf:
                                break
                    except BlockingIOError:
                        pass
            return buf.decode("utf-8", "replace").strip()

        read_reply(0.15)
        for c in args.commands:
            if not c.startswith("!"):
                c = "!" + c
            os.write(fd, (c + "\n").encode("ascii"))
            print(f"> {c}  =>  {read_reply(0.5)}")
    finally:
        os.close(fd)
    return 0


if __name__ == "__main__":
    sys.exit(main())
