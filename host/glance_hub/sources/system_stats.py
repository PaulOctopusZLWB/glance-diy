from __future__ import annotations

import asyncio
import ctypes
import re
import subprocess
import time
from collections import deque
from typing import Callable

from ..models import MacSystemState

# macOS Mach host_statistics constants
_HOST_CPU_LOAD_INFO = 3
_HOST_CPU_LOAD_INFO_COUNT = 4
_HOST_VM_INFO64 = 4
_HOST_VM_INFO64_COUNT = 38


class _HostCpuLoadInfo(ctypes.Structure):
    _fields_ = [("cpu_ticks", ctypes.c_uint32 * 4)]  # user, system, idle, nice


class _VMStatistics64(ctypes.Structure):
    _fields_ = [
        ("free_count", ctypes.c_uint32),
        ("active_count", ctypes.c_uint32),
        ("inactive_count", ctypes.c_uint32),
        ("wire_count", ctypes.c_uint32),
        ("zero_fill_count", ctypes.c_uint64),
        ("reactivations", ctypes.c_uint64),
        ("pageins", ctypes.c_uint64),
        ("pageouts", ctypes.c_uint64),
        ("faults", ctypes.c_uint64),
        ("cow_faults", ctypes.c_uint64),
        ("lookups", ctypes.c_uint64),
        ("hits", ctypes.c_uint64),
        ("purges", ctypes.c_uint64),
        ("purgeable_count", ctypes.c_uint32),
        ("speculative_count", ctypes.c_uint32),
        ("decompressions", ctypes.c_uint64),
        ("compressions", ctypes.c_uint64),
        ("swapins", ctypes.c_uint64),
        ("swapouts", ctypes.c_uint64),
        ("compressor_page_count", ctypes.c_uint32),
        ("throttled_count", ctypes.c_uint32),
        ("external_page_count", ctypes.c_uint32),
        ("internal_page_count", ctypes.c_uint32),
        ("total_uncompressed_pages_in_compressor", ctypes.c_uint64),
    ]


class _MachProbes:
    """Zero-subprocess macOS Mach kernel probe for CPU % and Memory %."""

    def __init__(self) -> None:
        self._libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        self._libc.mach_host_self.restype = ctypes.c_uint32
        self._libc.host_statistics.argtypes = [
            ctypes.c_uint32,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint32),
        ]
        self._libc.host_statistics.restype = ctypes.c_int
        self._libc.host_statistics64.argtypes = [
            ctypes.c_uint32,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint32),
        ]
        self._libc.host_statistics64.restype = ctypes.c_int
        self._host = self._libc.mach_host_self()
        self._prev_ticks: tuple[int, int, int, int] | None = None
        self._total_mem_bytes = self._read_total_mem()
        self._page_size = self._read_page_size()

    def _read_total_mem(self) -> int:
        val = ctypes.c_uint64(0)
        size = ctypes.c_size_t(ctypes.sizeof(val))
        if self._libc.sysctlbyname(b"hw.memsize", ctypes.byref(val), ctypes.byref(size), None, 0) == 0:
            return int(val.value)
        return 16 * 1024 * 1024 * 1024

    def _read_page_size(self) -> int:
        val = ctypes.c_uint32(16384)
        size = ctypes.c_size_t(ctypes.sizeof(val))
        if self._libc.sysctlbyname(b"hw.pagesize", ctypes.byref(val), ctypes.byref(size), None, 0) == 0:
            return max(4096, int(val.value))
        return 16384

    def sample_cpu_pct(self) -> int:
        info = _HostCpuLoadInfo()
        count = ctypes.c_uint32(_HOST_CPU_LOAD_INFO_COUNT)
        kr = self._libc.host_statistics(self._host, _HOST_CPU_LOAD_INFO, ctypes.byref(info), ctypes.byref(count))
        if kr != 0:
            return 0
        cur = tuple(int(info.cpu_ticks[i]) for i in range(4))
        if self._prev_ticks is None:
            self._prev_ticks = cur
            return 0
        diffs = [(cur[i] - self._prev_ticks[i]) & 0xFFFFFFFF for i in range(4)]
        self._prev_ticks = cur
        total = sum(diffs)
        if total <= 0:
            return 0
        busy = diffs[0] + diffs[1] + diffs[3]  # user + system + nice
        return max(0, min(100, int(round(100.0 * busy / total))))

    def sample_mem_pct(self) -> int:
        vm = _VMStatistics64()
        count = ctypes.c_uint32(_HOST_VM_INFO64_COUNT)
        kr = self._libc.host_statistics64(self._host, _HOST_VM_INFO64, ctypes.byref(vm), ctypes.byref(count))
        if kr != 0 or self._total_mem_bytes <= 0:
            return 0
        # Matches macOS Activity Monitor "Memory Used": (internal - purgeable) + wired + compressor
        app_pages = max(0, int(vm.internal_page_count) - int(vm.purgeable_count))
        used_pages = app_pages + int(vm.wire_count) + int(vm.compressor_page_count)
        used_bytes = used_pages * self._page_size
        return max(0, min(100, int(round(100.0 * used_bytes / self._total_mem_bytes))))


def parse_pmset_battery(output: str) -> tuple[int, bool]:
    """Parse `pmset -g batt` output -> (battery_pct or -1, on_ac_or_charging)."""
    m = re.search(r"(\d+)%", output)
    pct = int(m.group(1)) if m else -1
    low = output.lower()
    charging = ("ac power" in low) or (bool(re.search(r"\b(?:charging|charged)\b", low)) and "discharging" not in low)
    return pct, charging


def sample_battery_sync() -> tuple[int, bool]:
    try:
        res = subprocess.run(
            ["pmset", "-g", "batt"],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
        if res.returncode == 0:
            return parse_pmset_battery(res.stdout)
    except Exception:
        pass
    return -1, False


class MacSystemCollector:
    """Samples Mac CPU %, Memory % (2s via Mach kernel, zero subprocess), and Battery (15s)."""

    HISTORY_LEN = 36

    def __init__(self, on_update: Callable[[MacSystemState], None], interval_s: float = 2.0) -> None:
        self.on_update = on_update
        self.interval_s = interval_s
        self._probes = _MachProbes()
        self._cpu_hist: deque[int] = deque(maxlen=self.HISTORY_LEN)
        self._mem_hist: deque[int] = deque(maxlen=self.HISTORY_LEN)
        self._bat_pct = -1
        self._bat_chg = False
        self._last_bat_at = 0.0

    def sample_once(self) -> MacSystemState:
        now = time.time()
        cpu = self._probes.sample_cpu_pct()
        mem = self._probes.sample_mem_pct()
        if not self._cpu_hist:
            # Prime CPU baseline briefly on very first sample
            time.sleep(0.12)
            cpu = self._probes.sample_cpu_pct()
        self._cpu_hist.append(cpu)
        self._mem_hist.append(mem)

        if (now - self._last_bat_at) >= 15.0:
            self._bat_pct, self._bat_chg = sample_battery_sync()
            self._last_bat_at = now

        return MacSystemState(
            cpu_pct=cpu,
            mem_pct=mem,
            cpu_history=list(self._cpu_hist),
            mem_history=list(self._mem_hist),
            battery_pct=self._bat_pct,
            battery_charging=self._bat_chg,
            updated_at=now,
        )

    async def run(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            st = await asyncio.to_thread(self.sample_once)
            self.on_update(st)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=self.interval_s)
            except asyncio.TimeoutError:
                pass
