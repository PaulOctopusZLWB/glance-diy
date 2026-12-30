from __future__ import annotations

import asyncio
import json
import time
import urllib.request
from datetime import datetime
from typing import Callable

from ..models import ZhiJiStage, ZhiJiState


def _parse_iso(val: str | None) -> float:
    if not val:
        return 0.0
    try:
        return datetime.fromisoformat(val.replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def parse_zhiji_snapshot(data: dict) -> ZhiJiState:
    stages = [
        ZhiJiStage(
            key=str(s.get("key", "")),
            label=str(s.get("label", "")),
            status=str(s.get("status", "pending")),
            done=int(s.get("done") or 0),
            total=int(s.get("total") or 0),
            detail=s.get("detail"),
        )
        for s in (data.get("stages") or [])
        if isinstance(s, dict)
    ]
    device = data.get("device") or {}
    cur = data.get("current_item") or {}
    last_run = data.get("last_run") or {}

    active_stage = cur.get("stage_key")
    if not active_stage:
        for st in stages:
            if st.status == "running":
                active_stage = st.key
                break

    qpc = data.get("quick_pending_count")
    if qpc is not None:
        pending = max(0, int(qpc))
    else:
        pending = max(0, int(last_run.get("new_unknown_voices") or last_run.get("new_unattributed_segments") or 0))

    return ZhiJiState(
        connected=True,
        state=str(data.get("state", "idle")),
        headline=str(data.get("headline", "")),
        subheadline=str(data.get("subheadline", "")),
        progress=float(data.get("progress") or 0.0),
        eta_seconds=int(data["eta_seconds"]) if data.get("eta_seconds") is not None else None,
        active_stage_key=active_stage,
        current_item_label=cur.get("label"),
        current_item_detail=cur.get("detail"),
        stages=stages,
        device_connected=bool(device.get("connected", False)),
        device_label=device.get("label"),
        safe_to_eject=bool(device.get("safe_to_eject", False)),
        unseen_audio_count=int(device.get("unseen_audio_count") or 0),
        pending_voices=pending,
        imported_files=int(last_run.get("imported_files") or 0),
        completed_at=_parse_iso(last_run.get("finished_at")),
        updated_at=time.time(),
    )


def fetch_zhiji_sync(base_url: str = "http://127.0.0.1:8765", timeout: float = 2.0) -> ZhiJiState:
    try:
        req = urllib.request.Request(f"{base_url.rstrip('/')}/api/tray/status", headers={"Cache-Control": "no-cache"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if 200 <= resp.status < 300:
                return parse_zhiji_snapshot(json.loads(resp.read().decode("utf-8")))
    except Exception:
        pass
    return ZhiJiState(connected=False, state="offline", headline="知迹服务未连接", updated_at=time.time())


class ZhiJiCollector:
    """Subscribes to ZhiJi SSE (/api/tray/events) with automatic REST bootstrap and reconnect."""

    def __init__(self, on_update: Callable[[ZhiJiState], None], base_url: str = "http://127.0.0.1:8765") -> None:
        self.on_update = on_update
        self.base_url = base_url.rstrip("/")

    async def run(self, stop_event: asyncio.Event) -> None:
        backoff = 1.0
        while not stop_event.is_set():
            snap = await asyncio.to_thread(fetch_zhiji_sync, self.base_url)
            self.on_update(snap)
            try:
                await self._stream_sse(stop_event)
                backoff = 1.0
            except Exception:
                self.on_update(ZhiJiState(connected=False, state="offline", headline="知迹服务重连中…", updated_at=time.time()))
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=backoff)
            except asyncio.TimeoutError:
                pass
            backoff = min(5.0, backoff * 1.6)

    async def _stream_sse(self, stop_event: asyncio.Event) -> None:
        # Lightweight stdlib TCP SSE reader (no external HTTP client dependency)
        from urllib.parse import urlparse

        parsed = urlparse(self.base_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 8765
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=4.0)
        try:
            req = (
                f"GET /api/tray/events HTTP/1.1\r\n"
                f"Host: {host}:{port}\r\n"
                f"Accept: text/event-stream\r\n"
                f"Cache-Control: no-cache\r\n"
                f"Connection: keep-alive\r\n\r\n"
            )
            writer.write(req.encode("ascii"))
            await writer.drain()

            # Read HTTP response headers
            status_line = await asyncio.wait_for(reader.readline(), timeout=5.0)
            if b"200" not in status_line:
                raise RuntimeError(f"Unexpected SSE status: {status_line!r}")
            chunked = False
            while True:
                line = await asyncio.wait_for(reader.readline(), timeout=5.0)
                if line in (b"\r\n", b"\n", b""):
                    break
                if line.lower().startswith(b"transfer-encoding:") and b"chunked" in line.lower():
                    chunked = True

            event_name = "message"
            data_lines: list[str] = []

            async def read_sse_line() -> str | None:
                if not chunked:
                    raw = await asyncio.wait_for(reader.readline(), timeout=45.0)
                    return None if not raw else raw.decode("utf-8", "replace")
                # Simple line reader over chunked encoding via buffered wrapper
                return None

            if not chunked:
                while not stop_event.is_set():
                    line = await read_sse_line()
                    if line is None:
                        break
                    self._feed_line(line, event_name_box := [event_name], data_lines)
                    event_name = event_name_box[0]
            else:
                buf = bytearray()
                while not stop_event.is_set():
                    size_line = await asyncio.wait_for(reader.readline(), timeout=45.0)
                    if not size_line:
                        break
                    size_str = size_line.strip().split(b";", 1)[0]
                    if not size_str:
                        continue
                    chunk_size = int(size_str, 16)
                    if chunk_size == 0:
                        break
                    payload = await asyncio.wait_for(reader.readexactly(chunk_size), timeout=45.0)
                    await asyncio.wait_for(reader.readexactly(2), timeout=5.0)  # trailing CRLF
                    buf.extend(payload)
                    while True:
                        nl = buf.find(b"\n")
                        if nl == -1:
                            break
                        line_str = bytes(buf[: nl + 1]).decode("utf-8", "replace")
                        del buf[: nl + 1]
                        box = [event_name]
                        self._feed_line(line_str, box, data_lines)
                        event_name = box[0]
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    def _feed_line(self, raw_line: str, event_name_box: list[str], data_lines: list[str]) -> None:
        line = raw_line.rstrip("\r\n")
        if line == "":
            if data_lines:
                if event_name_box[0] == "tray.status":
                    try:
                        payload = json.loads("\n".join(data_lines))
                        self.on_update(parse_zhiji_snapshot(payload))
                    except Exception:
                        pass
                data_lines.clear()
            event_name_box[0] = "message"
        elif line.startswith(":"):
            return
        elif line.startswith("event:"):
            event_name_box[0] = line[6:].strip()
        elif line.startswith("data:"):
            part = line[5:]
            if part.startswith(" "):
                part = part[1:]
            data_lines.append(part)
