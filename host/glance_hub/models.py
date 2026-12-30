from __future__ import annotations

from dataclasses import dataclass, field
import time


@dataclass
class CodingAgentSession:
    id: str
    source: str
    project: str
    title: str
    state: str  # working, waiting, question, done, error, stale, idle
    action: str = ""
    detail: str = ""
    updated_at: float = field(default_factory=time.time)
    started_at: float = field(default_factory=time.time)
    output_tok_s: float = 0.0

    @property
    def priority(self) -> int:
        order = {
            "waiting": 100,
            "question": 95,
            "error": 90,
            "working": 60,
            "done": 30,
            "stale": 15,
            "idle": 5,
        }
        return order.get(self.state, 0)

    @property
    def needs_attention(self) -> bool:
        return self.state in ("waiting", "question", "error")


@dataclass
class CodingAgentsState:
    sessions: list[CodingAgentSession] = field(default_factory=list)
    working_count: int = 0
    attention_count: int = 0
    done_count: int = 0
    updated_at: float = field(default_factory=time.time)

    @property
    def primary(self) -> CodingAgentSession | None:
        if not self.sessions:
            return None
        return max(self.sessions, key=lambda s: (s.priority, s.updated_at))


@dataclass
class AgentSpeedSourceMetric:
    source: str
    phase: str  # generating, tools, idle
    output_tok_s: float
    active: int
    generating: int
    tools: int


@dataclass
class AgentSpeedState:
    lan_connected: bool = False
    phase: str = "idle"  # generating, tools, idle
    output_tok_s: float = 0.0
    estimated: bool = False
    active_sessions: int = 0
    generating_sessions: int = 0
    tools_sessions: int = 0
    sources: list[AgentSpeedSourceMetric] = field(default_factory=list)
    history: list[float] = field(default_factory=list)  # up to 60 1-second samples
    # From history.sqlite (today)
    today_requests: int = 0
    today_input_tokens: int = 0
    today_output_tokens: int = 0
    today_peak_tok_s: float = 0.0
    today_cost_usd: float = 0.0
    today_top_source: str = ""
    updated_at: float = field(default_factory=time.time)
    last_active_at: float = 0.0

    @property
    def today_total_tokens(self) -> int:
        """Agent Speed canonical total: input + output (input already includes cached/cache_write)."""
        return int(self.today_input_tokens) + int(self.today_output_tokens)


@dataclass
class ZhiJiStage:
    key: str
    label: str
    status: str  # done, running, pending
    done: int = 0
    total: int = 0
    detail: str | None = None


@dataclass
class ZhiJiState:
    connected: bool = False
    state: str = "offline"  # offline, idle, permission_blocked, importing, processing, recovering, enriching, needs_attention, completed
    headline: str = "知迹未连接"
    subheadline: str = ""
    progress: float = 0.0
    eta_seconds: int | None = None
    active_stage_key: str | None = None
    current_item_label: str | None = None
    current_item_detail: str | None = None
    stages: list[ZhiJiStage] = field(default_factory=list)
    device_connected: bool = False
    device_label: str | None = None
    safe_to_eject: bool = False
    unseen_audio_count: int = 0
    pending_voices: int = 0
    imported_files: int = 0
    completed_at: float = 0.0
    updated_at: float = field(default_factory=time.time)

    @property
    def is_working(self) -> bool:
        return self.state in ("importing", "processing", "recovering", "enriching")


@dataclass
class MacSystemState:
    cpu_pct: int = 0
    mem_pct: int = 0
    cpu_history: list[int] = field(default_factory=list)  # up to 36 samples (0..100)
    mem_history: list[int] = field(default_factory=list)  # up to 36 samples (0..100)
    battery_pct: int = -1  # -1 if unavailable / desktop
    battery_charging: bool = False
    updated_at: float = field(default_factory=time.time)


@dataclass
class HubSnapshot:
    coding: CodingAgentsState = field(default_factory=CodingAgentsState)
    speed: AgentSpeedState = field(default_factory=AgentSpeedState)
    zhiji: ZhiJiState = field(default_factory=ZhiJiState)
    system: MacSystemState = field(default_factory=MacSystemState)
    now: float = field(default_factory=time.time)
