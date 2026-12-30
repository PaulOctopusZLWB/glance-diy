from __future__ import annotations

from dataclasses import dataclass
import time

from .models import HubSnapshot
from .sources.coding_agents import pretty_source


SHORT_AGENT_NAMES = {
    "antigravity": "AGY",
    "claude": "Claude",
    "claudeCode": "Claude",
    "claudeDesktop": "Claude",
    "codex": "Codex",
    "gemini": "Gemini",
    "cursor": "Cursor",
    "opencode": "OpenCode",
    "kiro": "Kiro",
    "kimi": "Kimi",
    "workbuddy": "WB",
    "deepseek": "DSH",
    "grokBuild": "Grok",
}


def short_agent_name(src: str) -> str:
    return SHORT_AGENT_NAMES.get(src, pretty_source(src)[:8])


@dataclass
class ActiveTrigger:
    kind: str  # agent_done, zhiji_done, mic_eject, agent_attention, zhiji_blocked
    title: str
    subtitle: str
    source: str
    started_at: float
    expires_at: float | None  # None = persistent until condition clears
    priority: int
    extra_badge: str = ""
    seq: int = 0
    attention_state: str = ""  # waiting, question, error

    def is_expired(self, now: float) -> bool:
        return self.expires_at is not None and now >= self.expires_at

    def elapsed(self, now: float) -> float:
        return max(0.0, now - self.started_at)

    def remaining_pct(self, now: float) -> int:
        if self.expires_at is None:
            return 100
        dur = max(0.1, self.expires_at - self.started_at)
        rem = max(0.0, self.expires_at - now)
        return max(0, min(100, int(round(100.0 * rem / dur))))


class TriggerEngine:
    """
    Detects meaningful state transitions across Coding Agents, Agent Speed, and ZhiJi
    so completions, safe-to-eject moments, and approvals produce unmistakable visual cues
    without false-firing on startup or showing noisy historical backlogs (like 151 pending voices).
    """

    AGENT_DONE_HOLD = 12.0
    ZHIJI_DONE_HOLD = 14.0
    MIC_EJECT_HOLD = 12.0
    SPEED_BURST_MIN_SEC = 4.0
    SPEED_IDLE_GRACE_SEC = 2.0

    def __init__(self) -> None:
        self._initialized = False
        self._seq = 0
        self._prev_coding_states: dict[str, str] = {}
        self._prev_zhiji_working = False
        self._prev_zhiji_state = "offline"
        self._prev_safe_to_eject = False
        self._prev_attention_keys: set[str] = set()
        self._persistent_seqs: dict[str, int] = {}

        # Fallback completion detection for harnesses tracked only by Agent Speed (no Glance hook)
        self._speed_burst_start: float | None = None
        self._speed_burst_source: str = ""
        self._speed_idle_since: float | None = None
        self._last_agent_done_at: float = 0.0

        self._ephemeral: list[ActiveTrigger] = []
        self._last_flash_at: float = 0.0

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def inject_demo(self, trigger: ActiveTrigger) -> None:
        if trigger.seq == 0:
            trigger.seq = self._next_seq()
        self._ephemeral = [t for t in self._ephemeral if t.kind != trigger.kind]
        self._ephemeral.append(trigger)
        self._last_flash_at = trigger.started_at

    def update(self, snap: HubSnapshot) -> ActiveTrigger | None:
        now = snap.now

        # Prune expired ephemeral celebrations
        self._ephemeral = [t for t in self._ephemeral if not t.is_expired(now)]

        # Early-clear mic_eject if user already unplugged the mic
        if not snap.zhiji.device_connected:
            self._ephemeral = [t for t in self._ephemeral if t.kind != "mic_eject"]

        cur_coding_states = {s.id: s.state for s in snap.coding.sessions}
        cur_attention = {s.id for s in snap.coding.sessions if s.needs_attention}

        if not self._initialized:
            self._initialized = True
            self._prev_coding_states = cur_coding_states
            self._prev_zhiji_working = snap.zhiji.is_working
            self._prev_zhiji_state = snap.zhiji.state
            self._prev_safe_to_eject = snap.zhiji.device_connected and snap.zhiji.safe_to_eject
            self._prev_attention_keys = cur_attention
            return self._select_active(snap, now)

        # 1. Edge: Coding Agent working -> done (via hook)
        for s in snap.coding.sessions:
            prev = self._prev_coding_states.get(s.id)
            if s.state == "done" and prev in ("working", "waiting", "question"):
                self._push_ephemeral(
                    ActiveTrigger(
                        kind="agent_done",
                        title=f"{short_agent_name(s.source)} 完成",
                        subtitle=s.title or s.project or "任务已完成",
                        source=s.source,
                        started_at=now,
                        expires_at=now + self.AGENT_DONE_HOLD,
                        priority=85,
                        seq=self._next_seq(),
                    ),
                    now,
                )
                self._last_agent_done_at = now

        # 2. Fallback edge: Agent Speed sustained burst (>= 4s) -> idle (>= 2s)
        sp = snap.speed
        if sp.lan_connected:
            if sp.phase == "generating" and sp.output_tok_s >= 10.0:
                if self._speed_burst_start is None:
                    self._speed_burst_start = now
                if sp.sources:
                    top = max(sp.sources, key=lambda m: m.output_tok_s)
                    self._speed_burst_source = top.source
                self._speed_idle_since = None
            elif sp.phase == "idle" and sp.output_tok_s <= 0.1:
                if self._speed_burst_start is not None:
                    if self._speed_idle_since is None:
                        self._speed_idle_since = now
                    elif (now - self._speed_idle_since) >= self.SPEED_IDLE_GRACE_SEC:
                        burst_dur = self._speed_idle_since - self._speed_burst_start
                        self._speed_burst_start = None
                        self._speed_idle_since = None
                        if burst_dur >= self.SPEED_BURST_MIN_SEC and (now - self._last_agent_done_at) > 6.0:
                            src = self._speed_burst_source or "Agent"
                            self._push_ephemeral(
                                ActiveTrigger(
                                    kind="agent_done",
                                    title=f"{short_agent_name(src)} 完成",
                                    subtitle=f"本轮耗时 {int(burst_dur)}s",
                                    source=src,
                                    started_at=now,
                                    expires_at=now + self.AGENT_DONE_HOLD,
                                    priority=84,
                                    seq=self._next_seq(),
                                ),
                                now,
                            )
                            self._last_agent_done_at = now

        # 3. Edge: ZhiJi working -> completed / needs_attention (NO historical pending_voices clutter!)
        if self._prev_zhiji_working and not snap.zhiji.is_working and snap.zhiji.connected:
            if snap.zhiji.state in ("completed", "needs_attention", "idle"):
                n_files = snap.zhiji.imported_files
                sub = f"已处理 {n_files} 份录音" if n_files > 0 else "新录音已入库"
                badge = "可拔麦" if (snap.zhiji.device_connected and snap.zhiji.safe_to_eject) else ""
                self._push_ephemeral(
                    ActiveTrigger(
                        kind="zhiji_done",
                        title="转写完成",
                        subtitle=sub,
                        source="zhiji",
                        started_at=now,
                        expires_at=now + self.ZHIJI_DONE_HOLD,
                        priority=88,
                        extra_badge=badge,
                        seq=self._next_seq(),
                    ),
                    now,
                )

        # 4. Edge: DJI Mic safe_to_eject False -> True
        cur_safe = snap.zhiji.device_connected and snap.zhiji.safe_to_eject
        if cur_safe and not self._prev_safe_to_eject:
            sub = "后台继续转写" if snap.zhiji.is_working else "录音已安全拷完"
            self._push_ephemeral(
                ActiveTrigger(
                    kind="mic_eject",
                    title="可安全拔麦",
                    subtitle=sub,
                    source="zhiji",
                    started_at=now,
                    expires_at=now + self.MIC_EJECT_HOLD,
                    priority=90,
                    seq=self._next_seq(),
                ),
                now,
            )

        # 5. Edge: newly entered persistent attention
        new_att = cur_attention - self._prev_attention_keys
        if new_att:
            self._last_flash_at = now
            for k in new_att:
                self._persistent_seqs[f"att:{k}"] = self._next_seq()
        if snap.zhiji.state == "permission_blocked" and self._prev_zhiji_state != "permission_blocked":
            self._last_flash_at = now
            self._persistent_seqs["zj:blocked"] = self._next_seq()

        self._prev_coding_states = cur_coding_states
        self._prev_zhiji_working = snap.zhiji.is_working
        self._prev_zhiji_state = snap.zhiji.state
        self._prev_safe_to_eject = cur_safe
        self._prev_attention_keys = cur_attention

        return self._select_active(snap, now)

    def _push_ephemeral(self, trigger: ActiveTrigger, now: float) -> None:
        self._ephemeral = [t for t in self._ephemeral if t.kind != trigger.kind]
        self._ephemeral.append(trigger)
        self._last_flash_at = now

    def _select_active(self, snap: HubSnapshot, now: float) -> ActiveTrigger | None:
        candidates = list(self._ephemeral)

        primary = snap.coding.primary
        if primary and primary.needs_attention:
            labels = {"waiting": "等你批准", "question": "等你回答", "error": "需要检查"}
            key = f"att:{primary.id}"
            if key not in self._persistent_seqs:
                self._persistent_seqs[key] = self._next_seq()
            candidates.append(
                ActiveTrigger(
                    kind="agent_attention",
                    title=labels.get(primary.state, "需要处理"),
                    subtitle=f"{short_agent_name(primary.source)} · {primary.title or primary.project or '待确认'}",
                    source=primary.source,
                    started_at=primary.updated_at,
                    expires_at=None,
                    priority=100,
                    seq=self._persistent_seqs[key],
                    attention_state=primary.state,
                )
            )

        if snap.zhiji.state == "permission_blocked":
            if "zj:blocked" not in self._persistent_seqs:
                self._persistent_seqs["zj:blocked"] = self._next_seq()
            candidates.append(
                ActiveTrigger(
                    kind="zhiji_blocked",
                    title="等待授权",
                    subtitle="知迹权限受限",
                    source="zhiji",
                    started_at=snap.zhiji.updated_at,
                    expires_at=None,
                    priority=98,
                    seq=self._persistent_seqs["zj:blocked"],
                )
            )

        if not candidates:
            return None
        return max(candidates, key=lambda t: (t.priority, t.started_at))

    def brightness_override(self, now: float, base_brightness: int) -> int:
        """Retained for compatibility; native ESP32 firmware now drives smooth 38 FPS PWM pulses."""
        dt = now - self._last_flash_at
        if dt < 0 or dt > 1.6:
            return base_brightness
        if dt < 0.35 or (0.65 <= dt < 1.05):
            return 248
        if dt < 0.65:
            return max(90, int(base_brightness * 0.6))
        return base_brightness
