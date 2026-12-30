from __future__ import annotations

import asyncio
import json
import plistlib
import sqlite3
import time
from datetime import date
from pathlib import Path
from typing import Callable

import websockets

from ..models import AgentSpeedSourceMetric, AgentSpeedState

AGENT_SPEED_PLIST = Path.home() / "Library/Preferences/io.github.zoefix.agentspeed.plist"
AGENT_SPEED_DB = Path.home() / "Library/Application Support/AgentSpeed/history.sqlite"


def read_agent_speed_lan_config() -> tuple[bool, int, str | None]:
    """Reads Agent Speed's official Settings -> API -> Local Network config from its plist."""
    if not AGENT_SPEED_PLIST.exists():
        return False, 7247, None
    try:
        data = plistlib.loads(AGENT_SPEED_PLIST.read_bytes())
        raw = data.get("lan")
        if isinstance(raw, bytes):
            doc = json.loads(raw.decode("utf-8"))
        elif isinstance(raw, str):
            doc = json.loads(raw)
        elif isinstance(raw, dict):
            doc = raw
        else:
            return False, 7247, None
        srv = doc.get("server") or {}
        enabled = bool(srv.get("enabled", False))
        port = int(srv.get("port") or 7247)
        key = srv.get("key")
        return enabled, port, str(key) if key else None
    except Exception:
        return False, 7247, None


def read_today_sqlite_summary(db_path: Path = AGENT_SPEED_DB) -> dict:
    """Reads today's cumulative tokens, API-equivalent cost, and peak tok/s read-only from history.sqlite."""
    out = {
        "requests": 0,
        "input": 0,
        "output": 0,
        "cost_usd": 0.0,
        "peak_tok_s": 0.0,
        "top_source": "",
    }
    if not db_path.exists():
        return out
    today_str = date.today().isoformat()
    conn = None
    try:
        # Open read-only; if no -wal exists, fall back to immutable=1 so we never create WAL files
        wal_path = Path(str(db_path) + "-wal")
        uri = f"file:{db_path}?mode=ro" if wal_path.exists() else f"file:{db_path}?mode=ro&immutable=1"
        conn = sqlite3.connect(uri, uri=True, timeout=0.5)
        cur = conn.cursor()
        row = cur.execute(
            """
            SELECT COALESCE(SUM(requests), 0),
                   COALESCE(SUM(input), 0),
                   COALESCE(SUM(output), 0),
                   COALESCE(SUM(cost_micro_usd), 0)
            FROM contributions
            WHERE day = ?
            """,
            (today_str,),
        ).fetchone()
        if row:
            out["requests"] = int(row[0] or 0)
            out["input"] = int(row[1] or 0)
            out["output"] = int(row[2] or 0)
            out["cost_usd"] = float(row[3] or 0) / 1_000_000.0

        top = cur.execute(
            """
            SELECT source, SUM(output) AS s
            FROM contributions
            WHERE day = ?
            GROUP BY source
            ORDER BY s DESC
            LIMIT 1
            """,
            (today_str,),
        ).fetchone()
        if top and top[0]:
            out["top_source"] = str(top[0])

        peak = cur.execute("SELECT peak FROM day_peaks WHERE day = ?", (today_str,)).fetchone()
        if peak and peak[0] is not None:
            out["peak_tok_s"] = float(peak[0])
    except Exception:
        pass
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return out


class AgentSpeedCollector:
    """Combines Agent Speed v1.13.2 Local Network WebSocket (/v1/stream) with read-only history.sqlite."""

    def __init__(self, on_update: Callable[[AgentSpeedState], None]) -> None:
        self.on_update = on_update
        self.state = AgentSpeedState()
        self._current_day: str = date.today().isoformat()

    def _apply_sqlite(self, today_str: str | None = None, summary: dict | None = None) -> None:
        day_str = today_str or date.today().isoformat()
        if summary is None:
            summary = read_today_sqlite_summary()
        day_changed = (day_str != self._current_day)
        if day_changed:
            self._current_day = day_str
            self.state.today_peak_tok_s = float(summary["peak_tok_s"])
        else:
            self.state.today_peak_tok_s = max(self.state.today_peak_tok_s, float(summary["peak_tok_s"]))
        self.state.today_requests = summary["requests"]
        self.state.today_input_tokens = summary["input"]
        self.state.today_output_tokens = summary["output"]
        self.state.today_cost_usd = summary["cost_usd"]
        self.state.today_top_source = summary["top_source"]
        self.state.updated_at = time.time()

    def _apply_live_frame(self, frame: dict) -> None:
        if frame.get("type") != "live":
            return
        sessions = frame.get("sessions") or {}
        tok_s = float(frame.get("outputTokS") or 0.0)
        hist = (frame.get("history") or {}).get("outputTokS") or []
        sources: list[AgentSpeedSourceMetric] = []
        for entry in frame.get("sources") or []:
            if not isinstance(entry, dict):
                continue
            es = entry.get("sessions") or {}
            sources.append(
                AgentSpeedSourceMetric(
                    source=str(entry.get("source", "")),
                    phase=str(entry.get("phase", "idle")),
                    output_tok_s=float(entry.get("outputTokS") or 0.0),
                    active=int(es.get("active") or 0),
                    generating=int(es.get("generating") or 0),
                    tools=int(es.get("tools") or 0),
                )
            )
        now = time.time()
        self.state.lan_connected = True
        self.state.phase = str(frame.get("phase", "idle"))
        self.state.output_tok_s = tok_s
        self.state.estimated = bool(frame.get("estimated", False))
        self.state.active_sessions = int(sessions.get("active") or 0)
        self.state.generating_sessions = int(sessions.get("generating") or 0)
        self.state.tools_sessions = int(sessions.get("tools") or 0)
        self.state.sources = sources
        self.state.history = [float(v) for v in hist[-60:]]
        if tok_s > self.state.today_peak_tok_s:
            self.state.today_peak_tok_s = tok_s
        if tok_s > 0.1 or self.state.phase != "idle":
            self.state.last_active_at = now
        self.state.updated_at = now

    async def run(self, stop_event: asyncio.Event) -> None:
        sqlite_task = asyncio.create_task(self._poll_sqlite(stop_event))
        ws_task = asyncio.create_task(self._stream_lan(stop_event))
        try:
            await asyncio.gather(sqlite_task, ws_task)
        finally:
            sqlite_task.cancel()
            ws_task.cancel()

    async def _poll_sqlite(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            await asyncio.to_thread(self._apply_sqlite)
            self.on_update(self._clone())
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=3.0)
            except asyncio.TimeoutError:
                pass

    async def _stream_lan(self, stop_event: asyncio.Event) -> None:
        backoff = 1.0
        while not stop_event.is_set():
            enabled, port, key = read_agent_speed_lan_config()
            if not enabled or not key:
                if self.state.lan_connected:
                    self.state.lan_connected = False
                    self.state.output_tok_s = 0.0
                    self.state.phase = "idle"
                    self.on_update(self._clone())
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=3.0)
                except asyncio.TimeoutError:
                    pass
                continue

            url = f"ws://127.0.0.1:{port}/v1/stream"
            try:
                async with websockets.connect(
                    url,
                    additional_headers={"Authorization": f"Bearer {key}"},
                    open_timeout=3.0,
                    ping_interval=20.0,
                    ping_timeout=10.0,
                ) as ws:
                    backoff = 1.0
                    self.state.lan_connected = True
                    async for message in ws:
                        if stop_event.is_set():
                            break
                        if isinstance(message, (bytes, bytearray)):
                            message = message.decode("utf-8", "replace")
                        try:
                            frame = json.loads(message)
                            self._apply_live_frame(frame)
                            self.on_update(self._clone())
                        except Exception:
                            pass
            except Exception:
                self.state.lan_connected = False
                self.state.output_tok_s = 0.0
                self.state.phase = "idle"
                self.on_update(self._clone())
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=backoff)
            except asyncio.TimeoutError:
                pass
            backoff = min(5.0, backoff * 1.5)

    def _clone(self) -> AgentSpeedState:
        return AgentSpeedState(
            lan_connected=self.state.lan_connected,
            phase=self.state.phase,
            output_tok_s=self.state.output_tok_s,
            estimated=self.state.estimated,
            active_sessions=self.state.active_sessions,
            generating_sessions=self.state.generating_sessions,
            tools_sessions=self.state.tools_sessions,
            sources=list(self.state.sources),
            history=list(self.state.history),
            today_requests=self.state.today_requests,
            today_input_tokens=self.state.today_input_tokens,
            today_output_tokens=self.state.today_output_tokens,
            today_peak_tok_s=self.state.today_peak_tok_s,
            today_cost_usd=self.state.today_cost_usd,
            today_top_source=self.state.today_top_source,
            updated_at=self.state.updated_at,
            last_active_at=self.state.last_active_at,
        )
