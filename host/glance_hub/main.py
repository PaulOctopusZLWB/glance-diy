from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import os
import signal
import sys
import time
from datetime import datetime
from pathlib import Path

from .models import (
    AgentSpeedState,
    CodingAgentsState,
    HubSnapshot,
    MacSystemState,
    ZhiJiState,
)
from .sources.agent_speed import AgentSpeedCollector, read_today_sqlite_summary
from .sources.coding_agents import CodingAgentsCollector
from .sources.system_stats import MacSystemCollector
from .sources.zhiji import ZhiJiCollector, fetch_zhiji_sync
from .transport import DisplayTransport
from .triggers import ActiveTrigger, TriggerEngine, short_agent_name

CMD_DROP_FILE = Path.home() / ".config/glance/diy_cmd"
LOCK_FILE = Path.home() / ".config/glance/diy_hub.lock"


def acquire_instance_lock(lock_path: Path = LOCK_FILE) -> int | None:
    """Acquire non-blocking exclusive advisory lock so only one glance-hub holds the USB port."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        return fd
    except BlockingIOError:
        os.close(fd)
        return None


def _log_err(msg: str) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", file=sys.stderr, flush=True)


async def _run_supervised(name: str, coro_factory, stop_event: asyncio.Event) -> None:
    """Keep a background collector/loop alive across transient errors (sleep/wake, I/O glitches)."""
    backoff = 1.0
    while not stop_event.is_set():
        try:
            await coro_factory()
            return
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _log_err(f"[glance-hub] {name} error: {exc!r} (retrying in {backoff:.1f}s)")
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=backoff)
            except asyncio.TimeoutError:
                pass
            backoff = min(5.0, backoff * 1.5)


def _local_tz_offset_sec() -> int:
    offset = datetime.now().astimezone().utcoffset()
    return int(offset.total_seconds()) if offset is not None else 28800


def _fmt_eta(sec: int | None) -> str:
    if sec is None or sec <= 0:
        return ""
    if sec < 60:
        return f"{sec}s"
    return f"{(sec + 30) // 60}m"


def _zhiji_stage_code(stages: list) -> str:
    code = []
    for st in stages[:5]:
        if st.status == "done":
            code.append("d")
        elif st.status == "running":
            code.append("r")
        else:
            code.append("p")
    while len(code) < 5:
        code.append("p")
    return "".join(code)


def _zhiji_short_label(zj: ZhiJiState) -> str:
    if zj.headline:
        # Keep concise readable label without overflowing the 224px bottom dock
        lbl = zj.headline.replace("正在", "").strip()
        if len(lbl) <= 10:
            return lbl
    for st in zj.stages:
        if st.status == "running":
            if st.total > 0:
                return f"{st.label[:4]} {st.done}/{st.total}"
            return st.label[:6]
    return "知迹处理中"


def _normalize_speed_history(hist: list[float], max_points: int = 36) -> list[int]:
    if not hist:
        return []
    pts = hist[-max_points:]
    hi = max(max(pts), 40.0)
    return [max(0, min(100, int(round(100.0 * v / hi)))) for v in pts]


def build_state_payload(
    snap: HubSnapshot,
    active_trigger: ActiveTrigger | None,
    idle_sec: int,
    active_brightness: int = 195,
    standby_brightness: int = 58,
) -> dict:
    """
    Build the compact ~350-500 byte JSON state payload consumed by the native 38 FPS ESP32-C3 firmware.
    - Today's total token count (`tot`) is transmitted as an exact full integer (NO scientific notation).
    - ZhiJi historical `pending_voices` backlog (e.g. 151) is intentionally omitted.
    """
    # Map phase
    ph = "idle"
    if snap.speed.phase == "generating" or snap.speed.output_tok_s >= 0.5:
        ph = "gen"
    elif snap.speed.phase == "tools":
        ph = "tools"

    # Up to 2 active/recent Coding Agents
    ag_list: list[dict] = []
    seen_names: set[str] = set()
    state_map = {
        "working": "work",
        "waiting": "wait",
        "question": "quest",
        "error": "err",
        "done": "done",
        "stale": "idle",
        "idle": "idle",
    }
    for s in snap.coding.sessions:
        name = short_agent_name(s.source)
        if name in seen_names:
            continue
        seen_names.add(name)
        st = state_map.get(s.state, "idle")
        if st == "work" and s.action == "Running tools":
            st = "tools"
        ag_list.append({"n": name, "s": st})
        if len(ag_list) >= 2:
            break

    # ZhiJi compact real-time state (NO 151 backlog!)
    zj = snap.zhiji
    if not zj.connected:
        zj_st = "off"
    elif zj.state == "permission_blocked":
        zj_st = "blocked"
    elif zj.is_working:
        zj_st = "work"
    elif zj.device_connected and zj.safe_to_eject:
        zj_st = "eject"
    else:
        zj_st = "idle"

    zj_obj = {
        "st": zj_st,
        "lbl": _zhiji_short_label(zj) if zj_st == "work" else "",
        "pct": max(0, min(100, int(round(zj.progress * 100.0)))) if zj_st == "work" else 0,
        "eta": _fmt_eta(zj.eta_seconds) if zj_st == "work" else "",
        "seg": _zhiji_stage_code(zj.stages) if zj_st == "work" else "",
    }

    payload: dict = {
        "ts": int(snap.now),
        "tz": _local_tz_offset_sec(),
        "br": int(active_brightness),
        "sbr": int(standby_brightness),
        "idle": max(0, int(idle_sec)),
        "tok": round(float(snap.speed.output_tok_s), 1),
        "peak": int(round(snap.speed.today_peak_tok_s)),
        "cost": round(float(snap.speed.today_cost_usd), 2),
        "tot": int(snap.speed.today_total_tokens),
        "ph": ph,
        "ag": ag_list,
        "sh": _normalize_speed_history(snap.speed.history, 36),
        "cpu": int(snap.system.cpu_pct),
        "mem": int(snap.system.mem_pct),
        "ch": [int(v) for v in snap.system.cpu_history[-36:]],
        "mh": [int(v) for v in snap.system.mem_history[-36:]],
        "bat": int(snap.system.battery_pct),
        "chg": 1 if snap.system.battery_charging else 0,
        "zj": zj_obj,
    }

    if active_trigger is not None:
        kind_map = {
            "agent_done": "agent_done",
            "zhiji_done": "zhiji_done",
            "mic_eject": "mic_eject",
            "zhiji_blocked": "blocked",
        }
        if active_trigger.kind == "agent_attention":
            att_map = {"waiting": "wait", "question": "quest", "error": "err"}
            k = att_map.get(active_trigger.attention_state, "wait")
            alt = 1
        else:
            k = kind_map.get(active_trigger.kind, "agent_done")
            alt = 1 if active_trigger.expires_at is None else 0

        payload["tr"] = {
            "seq": int(active_trigger.seq),
            "k": k,
            "t": active_trigger.title[:16],
            "s": active_trigger.subtitle[:22],
            "b": active_trigger.extra_badge[:10],
            "p": active_trigger.remaining_pct(snap.now),
            "alt": alt,
        }

    return payload


async def run_daemon(
    port: str | None,
    fps: float,
    active_brightness: int,
    standby_brightness: int,
    zhiji_url: str | None = "http://127.0.0.1:8765",
) -> None:
    lock_fd = acquire_instance_lock()
    if lock_fd is None:
        _log_err(f"[glance-hub] Another instance already holds {LOCK_FILE}; exiting cleanly.")
        return

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop_event.set)

    snap = HubSnapshot()
    dirty = asyncio.Event()
    triggers = TriggerEngine()
    transport = DisplayTransport(port=port)
    last_activity_at = time.time()

    def on_coding(st: CodingAgentsState) -> None:
        snap.coding = st
        dirty.set()

    coding_collector = CodingAgentsCollector(on_update=on_coding, consume_files=True)

    def on_speed(st: AgentSpeedState) -> None:
        snap.speed = st
        coding_collector.update_speed_hint(st)
        dirty.set()

    def on_zhiji(st: ZhiJiState) -> None:
        snap.zhiji = st
        dirty.set()

    def on_system(st: MacSystemState) -> None:
        snap.system = st
        dirty.set()

    speed_collector = AgentSpeedCollector(on_update=on_speed)
    zhiji_collector = ZhiJiCollector(on_update=on_zhiji, base_url=zhiji_url) if zhiji_url else None
    system_collector = MacSystemCollector(on_update=on_system, interval_s=2.0)

    def _consume_drop_cmd() -> str | None:
        if not CMD_DROP_FILE.exists():
            return None
        try:
            cmd = CMD_DROP_FILE.read_text(encoding="utf-8").strip()
            CMD_DROP_FILE.unlink(missing_ok=True)
            return cmd or None
        except Exception:
            return None

    async def sync_loop() -> None:
        nonlocal last_activity_at
        min_interval = 1.0 / max(1.0, fps)
        last_push = 0.0
        while not stop_event.is_set():
            try:
                drop_cmd = _consume_drop_cmd()
                if drop_cmd:
                    await asyncio.to_thread(transport.send_command, drop_cmd)

                snap.now = time.time()
                active_trig = triggers.update(snap)
                is_busy = (
                    active_trig is not None
                    or snap.speed.output_tok_s > 0.1
                    or snap.speed.phase != "idle"
                    or snap.coding.working_count > 0
                    or snap.coding.attention_count > 0
                    or snap.zhiji.is_working
                )
                if is_busy:
                    last_activity_at = snap.now

                wait_timeout = 0.25 if is_busy else 1.0
                try:
                    await asyncio.wait_for(dirty.wait(), timeout=wait_timeout)
                except asyncio.TimeoutError:
                    pass
                dirty.clear()

                now = time.time()
                wait = min_interval - (now - last_push)
                if wait > 0:
                    await asyncio.sleep(wait)

                snap.now = time.time()
                active_trig = triggers.update(snap)
                idle_sec = 0 if is_busy else int(max(0.0, snap.now - last_activity_at))

                payload = build_state_payload(
                    snap=snap,
                    active_trigger=active_trig,
                    idle_sec=idle_sec,
                    active_brightness=active_brightness,
                    standby_brightness=standby_brightness,
                )
                await asyncio.to_thread(transport.send_state, payload)
                last_push = time.time()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _log_err(f"[glance-hub] sync_loop tick error: {exc!r}")
                await asyncio.sleep(1.0)

    tasks = [
        asyncio.create_task(_run_supervised("coding_agents", lambda: coding_collector.run(stop_event), stop_event)),
        asyncio.create_task(_run_supervised("agent_speed", lambda: speed_collector.run(stop_event), stop_event)),
        asyncio.create_task(_run_supervised("mac_system", lambda: system_collector.run(stop_event), stop_event)),
        asyncio.create_task(_run_supervised("sync_loop", sync_loop, stop_event)),
    ]
    if zhiji_collector is not None:
        tasks.append(asyncio.create_task(_run_supervised("zhiji", lambda: zhiji_collector.run(stop_event), stop_event)))
    try:
        await stop_event.wait()
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        transport.close()
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)
        except OSError:
            pass


def send_demo_cmd(which: str, direct_port: str | None = None) -> None:
    """Trigger a live demo mode/animation on the connected Glance screen."""
    cmd = f"!demo {which}"
    if direct_port:
        tr = DisplayTransport(port=direct_port)
        print(tr.send_command(cmd))
        tr.close()
        return
    CMD_DROP_FILE.parent.mkdir(parents=True, exist_ok=True)
    CMD_DROP_FILE.write_text(cmd + "\n", encoding="utf-8")
    print(f"Queued {cmd} to live glance-diy daemon via {CMD_DROP_FILE}")


def print_status() -> None:
    summary = read_today_sqlite_summary()
    total = int(summary["input"]) + int(summary["output"])
    zj = fetch_zhiji_sync()
    print(f"今日使用 Token (精确整数): {total}  ({total:,})")
    print(f"  - Input (含 Cache): {summary['input']:,}")
    print(f"  - Output:           {summary['output']:,}")
    print(f"  - Requests:         {summary['requests']:,}")
    print(f"  - 今日峰值:         {summary['peak_tok_s']:.1f} tok/s")
    print(f"  - 今日费用估算:     ${summary['cost_usd']:.2f}")
    print(f"知迹实时状态:         {zj.state} (device={zj.device_connected}, safe_to_eject={zj.safe_to_eject})")


def cli() -> None:
    parser = argparse.ArgumentParser(description="Glance DIY Native 30-36 FPS Host State Hub")
    sub = parser.add_subparsers(dest="cmd")

    run_p = sub.add_parser("run", help="Run live USB-CDC JSON state sync daemon")
    run_p.add_argument("--port", default=None, help="Preferred serial port (default: auto /dev/cu.usbmodem*)")
    run_p.add_argument("--fps", type=float, default=4.0, help="Max JSON sync Hz (ESP32 renders at 30-36 FPS natively)")
    run_p.add_argument("--brightness", type=int, default=195, help="Active brightness 0-255")
    run_p.add_argument("--standby-brightness", type=int, default=58, help="Standby brightness 0-255")
    run_p.add_argument(
        "--zhiji-url",
        default=os.environ.get("GLANCE_ZHIJI_URL", "http://127.0.0.1:8765"),
        help="Optional WenJun/ZhiJi local SSE backend URL (pass empty string or --no-zhiji to disable)",
    )
    run_p.add_argument("--no-zhiji", action="store_true", help="Disable optional WenJun/ZhiJi SSE collector")

    demo_p = sub.add_parser("demo", help="Preview a live 30-36 FPS screen/trigger on Glance")
    demo_p.add_argument(
        "which",
        choices=["agent_done", "zhiji_done", "mic_eject", "wait", "standby", "unplugged", "deposit", "live"],
    )
    demo_p.add_argument("--port", default=None, help="Send directly to port instead of queuing to daemon")

    sub.add_parser("status", help="Print live today full-integer token count and optional WenJun/ZhiJi status")

    args = parser.parse_args()
    if args.cmd == "demo":
        send_demo_cmd(args.which, direct_port=args.port)
    elif args.cmd == "status":
        print_status()
    else:
        zhiji_url = None if getattr(args, "no_zhiji", False) else (getattr(args, "zhiji_url", None) or None)
        asyncio.run(
            run_daemon(
                port=getattr(args, "port", None),
                fps=getattr(args, "fps", 4.0),
                active_brightness=getattr(args, "brightness", 195),
                standby_brightness=getattr(args, "standby_brightness", 58),
                zhiji_url=zhiji_url,
            )
        )


if __name__ == "__main__":
    cli()
