from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Callable

from ..models import AgentSpeedState, CodingAgentSession, CodingAgentsState

GLANCE_EVENTS_DIR = Path.home() / ".config/glance/events"

SOURCE_LABELS = {
    "antigravity": "Antigravity",
    "claude": "Claude Code",
    "claudeCode": "Claude Code",
    "claudeDesktop": "Claude",
    "codex": "Codex",
    "gemini": "Gemini CLI",
    "cursor": "Cursor",
    "opencode": "OpenCode",
    "kiro": "Kiro",
    "kimi": "Kimi",
    "workbuddy": "WorkBuddy",
    "deepseek": "DSH",
    "grokBuild": "Grok",
}


def pretty_source(src: str) -> str:
    return SOURCE_LABELS.get(src, src)


class CodingAgentsCollector:
    """
    Aggregates Coding Agent states from TWO local sources:
      1. ~/.config/glance/events/*.json (written by Glance observer hooks for Antigravity, Gemini, Claude, etc.)
      2. Agent Speed's live per-source phases (covers all 25 harnesses even without Glance hooks)
    """

    STALE_AFTER_SEC = 300.0
    DONE_EXPIRE_SEC = 600.0
    IDLE_EXPIRE_SEC = 180.0

    def __init__(
        self,
        on_update: Callable[[CodingAgentsState], None],
        events_dir: Path = GLANCE_EVENTS_DIR,
        consume_files: bool = True,
    ) -> None:
        self.on_update = on_update
        self.events_dir = events_dir
        self.consume_files = consume_files
        self._hook_sessions: dict[str, CodingAgentSession] = {}
        self._seen_files: set[str] = set()
        self._speed_state: AgentSpeedState | None = None

    def update_speed_hint(self, speed: AgentSpeedState) -> None:
        self._speed_state = speed
        self._emit()

    def scan_events_once(self) -> bool:
        changed = False
        if not self.events_dir.exists():
            return False
        files = sorted(self.events_dir.glob("*.json"))
        for f in files:
            key = f.name
            if key in self._seen_files:
                continue
            try:
                raw = f.read_text(encoding="utf-8")
                ev = json.loads(raw)
                self._apply_event(ev)
                changed = True
                if self.consume_files:
                    try:
                        f.unlink()
                    except OSError:
                        self._seen_files.add(key)
                else:
                    self._seen_files.add(key)
            except Exception:
                self._seen_files.add(key)
        return changed

    def _apply_event(self, ev: dict) -> None:
        sid = str(ev.get("id") or "").strip()
        if not sid:
            return
        kind = str(ev.get("kind") or ev.get("state") or "working").lower()
        now = float(ev.get("at") or time.time())
        if kind == "end":
            self._hook_sessions.pop(sid, None)
            return
        existing = self._hook_sessions.get(sid)
        source = str(ev.get("source") or (existing.source if existing else "agent"))
        project = str(ev.get("project") or (existing.project if existing else ""))
        title = str(ev.get("title") or (existing.title if existing else "") or project or source)
        action = str(ev.get("action") or (existing.action if existing else ""))
        detail = str(ev.get("detail") or "")
        started_at = existing.started_at if existing else now
        if existing and existing.state in ("done", "idle", "error") and kind == "working":
            started_at = now
        self._hook_sessions[sid] = CodingAgentSession(
            id=sid,
            source=source,
            project=project,
            title=title,
            state=kind,
            action=action,
            detail=detail,
            updated_at=now,
            started_at=started_at,
        )

    def _prune_and_build(self) -> CodingAgentsState:
        now = time.time()
        to_delete: list[str] = []
        active_list: list[CodingAgentSession] = []
        represented_sources: set[str] = set()

        for sid, s in self._hook_sessions.items():
            age = max(0.0, now - s.updated_at)
            state = s.state
            if state == "working" and age > self.STALE_AFTER_SEC:
                state = "stale"
            if state == "done" and age > self.DONE_EXPIRE_SEC:
                to_delete.append(sid)
                continue
            if state in ("idle", "stale") and age > self.IDLE_EXPIRE_SEC + self.STALE_AFTER_SEC:
                to_delete.append(sid)
                continue

            # Enrich speed if matching AgentSpeed source
            spd = 0.0
            if self._speed_state:
                for m in self._speed_state.sources:
                    if m.source.lower() == s.source.lower() or (
                        m.source == "claudeCode" and s.source == "claude"
                    ):
                        spd = m.output_tok_s
                        if m.phase in ("generating", "tools") and state == "stale":
                            state = "working"
                        break

            represented_sources.add(s.source.lower())
            active_list.append(
                CodingAgentSession(
                    id=s.id,
                    source=s.source,
                    project=s.project,
                    title=s.title,
                    state=state,
                    action=s.action,
                    detail=s.detail,
                    updated_at=s.updated_at,
                    started_at=s.started_at,
                    output_tok_s=spd,
                )
            )

        for sid in to_delete:
            self._hook_sessions.pop(sid, None)

        # Synthesize sessions from Agent Speed for active harnesses without Glance hooks (e.g., Codex, Claude)
        if self._speed_state and self._speed_state.lan_connected:
            for m in self._speed_state.sources:
                norm = "claude" if m.source in ("claudeCode", "claudeDesktop") else m.source.lower()
                if norm in represented_sources:
                    continue
                if m.phase in ("generating", "tools") or m.output_tok_s > 0.1:
                    active_list.append(
                        CodingAgentSession(
                            id=f"speed:{m.source}",
                            source=m.source,
                            project=pretty_source(m.source),
                            title=f"{pretty_source(m.source)} 正在{'生成输出' if m.phase == 'generating' else '执行工具'}",
                            state="working",
                            action="Generating" if m.phase == "generating" else "Running tools",
                            detail=f"{m.output_tok_s:.1f} tok/s · {m.active} 会话",
                            updated_at=self._speed_state.updated_at,
                            started_at=self._speed_state.updated_at,
                            output_tok_s=m.output_tok_s,
                        )
                    )

        active_list.sort(key=lambda s: (s.priority, s.updated_at), reverse=True)
        return CodingAgentsState(
            sessions=active_list,
            working_count=sum(1 for s in active_list if s.state == "working"),
            attention_count=sum(1 for s in active_list if s.needs_attention),
            done_count=sum(1 for s in active_list if s.state == "done"),
            updated_at=now,
        )

    def _emit(self) -> None:
        self.on_update(self._prune_and_build())

    async def run(self, stop_event: asyncio.Event) -> None:
        self.scan_events_once()
        self._emit()
        while not stop_event.is_set():
            self.scan_events_once()
            self._emit()
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=0.5)
            except asyncio.TimeoutError:
                pass
