from __future__ import annotations

import fcntl
import glob
import json
import os
import select
import struct
import termios
import time

# Legacy binary constants retained for unit test compatibility
MAGIC = b"GLNC"
CMD_JPEG = 0x01
CMD_BRIGHTNESS = 0x02
CMD_PING = 0x03

# macOS ioctl constants for modem control bits
_TIOCMBIS = 0x8004746C
_TIOCMBIC = 0x8004746B
_TIOCM_DTR = 0x002
_TIOCM_RTS = 0x004


def find_esp32_ports(preferred: str | None = None) -> list[str]:
    """Return candidate USB-CDC ports, putting preferred first if currently plugged in."""
    ports: list[str] = []
    if preferred and os.path.exists(preferred):
        ports.append(preferred)
    for p in sorted(glob.glob("/dev/cu.usbmodem*")):
        if p not in ports:
            ports.append(p)
    return ports


def find_esp32_port(preferred: str | None = None) -> str | None:
    ports = find_esp32_ports(preferred)
    return ports[0] if ports else None


class DisplayTransport:
    """
    Ultra-lightweight JSON-line USB-CDC client for the native 38 FPS ESP32-C3 firmware.
    - Uses raw POSIX termios with HUPCL cleared + DTR=1/RTS=0 so opening/closing never resets ESP32.
    - Handles Thunderbolt dock hot-unplug / hot-replug seamlessly even when /dev/cu.usbmodem* changes.
    - Each JSON state line is ~350-500 bytes (< 1ms transfer, 8x inside HWCDC's 4KB RX buffer).
    """

    def __init__(self, port: str | None = None) -> None:
        self.preferred_port = port
        self._fd: int | None = None
        self._active_port: str | None = None
        self._last_connect_attempt: float = 0.0
        self._last_send_at: float = 0.0

    @property
    def connected(self) -> bool:
        return self._fd is not None

    @property
    def active_port(self) -> str | None:
        return self._active_port

    def _open_port(self, port: str) -> bool:
        fd = None
        try:
            fd = os.open(port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
            attrs = termios.tcgetattr(fd)
            attrs[0] = 0
            attrs[1] = 0
            attrs[2] = (
                attrs[2]
                & ~(termios.PARENB | termios.CSTOPB | termios.CSIZE | termios.CRTSCTS | termios.HUPCL)
            ) | termios.CS8 | termios.CLOCAL | termios.CREAD
            attrs[3] = 0
            termios.tcsetattr(fd, termios.TCSANOW, attrs)
            fcntl.ioctl(fd, _TIOCMBIS, struct.pack("I", _TIOCM_DTR))
            fcntl.ioctl(fd, _TIOCMBIC, struct.pack("I", _TIOCM_RTS))
            self._fd = fd
            self._active_port = port
            self._drain(0.08)
            if self.ping():
                return True
            # Fresh power-on settle retry
            time.sleep(0.5)
            self._drain(0.08)
            if self.ping():
                return True
            self.close()
            return False
        except Exception:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            self._fd = None
            self._active_port = None
            return False

    def connect(self, throttle_s: float = 1.0) -> bool:
        now = time.time()
        if (now - self._last_connect_attempt) < throttle_s:
            return False
        self._last_connect_attempt = now
        self.close()
        for port in find_esp32_ports(self.preferred_port):
            if self._open_port(port):
                return True
        return False

    def close(self) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None
        self._active_port = None

    def _drain(self, wait: float = 0.02) -> bytes:
        if self._fd is None:
            return b""
        out = bytearray()
        deadline = time.time() + wait
        while True:
            rem = max(0.0, deadline - time.time())
            r, _, _ = select.select([self._fd], [], [], rem)
            if not r:
                break
            try:
                chunk = os.read(self._fd, 4096)
                if not chunk:
                    break
                out.extend(chunk)
            except (BlockingIOError, OSError):
                break
            if time.time() >= deadline:
                break
        return bytes(out)

    def _read_line(self, timeout: float = 0.5) -> str:
        if self._fd is None:
            return ""
        buf = bytearray()
        deadline = time.time() + timeout
        while time.time() < deadline:
            rem = max(0.0, deadline - time.time())
            r, _, _ = select.select([self._fd], [], [], min(0.05, rem))
            if r:
                try:
                    chunk = os.read(self._fd, 256)
                    if not chunk:
                        # EOF indicates device unplugged
                        raise OSError("USB CDC EOF")
                    buf.extend(chunk)
                    if b"\n" in buf:
                        break
                except BlockingIOError:
                    pass
        return buf.decode("utf-8", "replace").strip()

    def _write_all(self, data: bytes) -> None:
        assert self._fd is not None
        mv = memoryview(data)
        pos = 0
        total = len(data)
        while pos < total:
            _, w, _ = select.select([], [self._fd], [], 0.6)
            if not w:
                raise TimeoutError("USB write timeout")
            written = os.write(self._fd, mv[pos:total])
            if written <= 0:
                raise OSError("USB write returned 0")
            pos += written

    def send_command(self, line: str, timeout: float = 0.6) -> str | None:
        """Send a raw newline-terminated command (!info, !demo ..., PING) and return reply line."""
        if not self.connected:
            if not self.connect():
                return None
        payload = (line.rstrip("\r\n") + "\n").encode("utf-8")
        try:
            self._drain(0.0)
            self._write_all(payload)
            reply = self._read_line(timeout=timeout)
            self._last_send_at = time.time()
            if not reply:
                self.close()
                return None
            return reply
        except OSError:
            self.close()
            return None
        except Exception:
            self.close()
            return None

    def ping(self) -> bool:
        if not self.connected:
            return False
        try:
            self._drain(0.0)
            self._write_all(b"PING\n")
            reply = self._read_line(timeout=0.35)
            return "PONG" in reply
        except Exception:
            return False

    def send_state(self, state_dict: dict) -> bool:
        """Send compact JSON state frame `J{...}\\n` and verify `OK` ACK."""
        if not self.connected:
            if not self.connect():
                return False
        # Verify device node still exists on hot-unplug (macOS keeps stale fd briefly on some docks)
        if self._active_port and not os.path.exists(self._active_port):
            self.close()
            return False
        encoded = b"J" + json.dumps(state_dict, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
        try:
            self._drain(0.0)
            self._write_all(encoded)
            reply = self._read_line(timeout=0.5)
            self._last_send_at = time.time()
            if "OK" in reply:
                return True
            if "ERR" in reply:
                return False
            self.close()
            return False
        except Exception:
            self.close()
            return False
