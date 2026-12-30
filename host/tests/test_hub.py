import json
import time
from pathlib import Path

from glance_hub.main import acquire_instance_lock, build_state_payload
from glance_hub.sources.agent_speed import AgentSpeedCollector
from glance_hub.models import (
    AgentSpeedSourceMetric,
    AgentSpeedState,
    CodingAgentSession,
    CodingAgentsState,
    HubSnapshot,
    MacSystemState,
    ZhiJiStage,
    ZhiJiState,
)
from glance_hub.sources.coding_agents import CodingAgentsCollector
from glance_hub.sources.system_stats import MacSystemCollector, parse_pmset_battery
from glance_hub.sources.zhiji import parse_zhiji_snapshot
from glance_hub.triggers import TriggerEngine


def test_parse_zhiji_snapshot():
    raw = {
        "state": "needs_attention",
        "headline": "145 段发言待确认归属",
        "subheadline": "已自动处理 3 份录音",
        "progress": 1.0,
        "device": {"connected": True, "label": "DJI Mic 3 (NO NAME)", "safe_to_eject": True},
        "stages": [{"key": "import", "label": "导入拷贝", "status": "done", "done": 3, "total": 3}],
        "quick_pending_count": 144,
        "last_run": {"imported_files": 3},
    }
    st = parse_zhiji_snapshot(raw)
    assert st.connected is True
    assert st.state == "needs_attention"
    assert st.pending_voices == 144
    assert st.safe_to_eject is True


def test_coding_agents_priority_and_consumption(tmp_path: Path):
    (tmp_path / "01.json").write_text(
        json.dumps({"id": "s1", "source": "antigravity", "project": "p1", "title": "任务A", "kind": "working", "at": time.time()}),
        encoding="utf-8",
    )
    (tmp_path / "02.json").write_text(
        json.dumps({"id": "s2", "source": "codex", "project": "p2", "title": "审批B", "kind": "waiting", "detail": "确认部署", "at": time.time()}),
        encoding="utf-8",
    )
    latest = []
    c = CodingAgentsCollector(on_update=latest.append, events_dir=tmp_path, consume_files=True)
    assert c.scan_events_once() is True
    c._emit()
    assert latest[-1].primary is not None
    assert latest[-1].primary.id == "s2"
    assert list(tmp_path.glob("*.json")) == []


def test_trigger_engine_edge_transitions_and_no_151_clutter():
    eng = TriggerEngine()
    t0 = 1000.0

    # Initial snapshot should NOT fire spurious completion celebrations
    s0 = HubSnapshot(
        coding=CodingAgentsState(
            sessions=[CodingAgentSession(id="a1", source="antigravity", project="p", title="T", state="working")],
            working_count=1,
        ),
        zhiji=ZhiJiState(connected=True, state="processing", progress=0.5, device_connected=True, safe_to_eject=False),
        now=t0,
    )
    assert eng.update(s0) is None

    # 1. Agent working -> done fires agent_done with monotonic seq
    s1 = HubSnapshot(
        coding=CodingAgentsState(
            sessions=[CodingAgentSession(id="a1", source="antigravity", project="p", title="T", state="done")],
            done_count=1,
        ),
        zhiji=s0.zhiji,
        now=t0 + 1.0,
    )
    tr1 = eng.update(s1)
    assert tr1 is not None and tr1.kind == "agent_done" and tr1.seq >= 1

    # 2. DJI Mic safe_to_eject False -> True fires mic_eject (higher priority than agent_done)
    s2 = HubSnapshot(
        coding=s1.coding,
        zhiji=ZhiJiState(connected=True, state="processing", progress=0.7, device_connected=True, safe_to_eject=True),
        now=t0 + 2.0,
    )
    tr2 = eng.update(s2)
    assert tr2 is not None and tr2.kind == "mic_eject" and tr2.seq > tr1.seq

    # 3. Unplugging mic immediately clears mic_eject early
    s3 = HubSnapshot(
        coding=s1.coding,
        zhiji=ZhiJiState(connected=True, state="processing", progress=0.8, device_connected=False, safe_to_eject=False),
        now=t0 + 3.0,
    )
    tr3 = eng.update(s3)
    assert tr3 is not None and tr3.kind == "agent_done"

    # 4. ZhiJi processing -> needs_attention fires zhiji_done WITHOUT historical 151 backlog clutter
    s4 = HubSnapshot(
        coding=s1.coding,
        zhiji=ZhiJiState(connected=True, state="needs_attention", progress=1.0, pending_voices=151, imported_files=2),
        now=t0 + 4.0,
    )
    tr4 = eng.update(s4)
    assert tr4 is not None and tr4.kind == "zhiji_done"
    assert "151" not in tr4.subtitle
    assert "2" in tr4.subtitle


def test_mac_system_stats_and_battery_parser():
    pct, chg = parse_pmset_battery(
        "Now drawing from 'AC Power'\n -InternalBattery-0 (id=1)\t94%; charging; 0:15 remaining present: true\n"
    )
    assert pct == 94 and chg is True

    pct2, chg2 = parse_pmset_battery(
        "Now drawing from 'Battery Power'\n -InternalBattery-0 (id=1)\t62%; discharging; 4:10 remaining\n"
    )
    assert pct2 == 62 and chg2 is False

    collector = MacSystemCollector(on_update=lambda _: None)
    st = collector.sample_once()
    assert 0 <= st.cpu_pct <= 100
    assert 0 <= st.mem_pct <= 100
    assert len(st.cpu_history) == 1 and len(st.mem_history) == 1


def test_json_state_payload_full_int_tokens_and_size_budget():
    now = time.time()
    snap = HubSnapshot(
        coding=CodingAgentsState(
            sessions=[
                CodingAgentSession(id="a", source="antigravity", project="glance-diy", title="测试", state="working"),
                CodingAgentSession(id="b", source="codex", project="wenjun", title="审查", state="working", action="Running tools"),
            ],
            working_count=2,
        ),
        speed=AgentSpeedState(
            lan_connected=True,
            phase="generating",
            output_tok_s=245.6,
            active_sessions=2,
            sources=[AgentSpeedSourceMetric("antigravity", "generating", 245.6, 2, 1, 1)],
            history=[10, 40, 90, 150, 210, 245],
            today_requests=388,
            today_input_tokens=101_986_213,
            today_output_tokens=1_027_505,
            today_peak_tok_s=432.0,
            today_cost_usd=2.68,
        ),
        zhiji=ZhiJiState(
            connected=True,
            state="needs_attention",  # Idle with 151 backlog -> MUST map to zj.st == "idle" (NOT show 151!)
            pending_voices=151,
            stages=[ZhiJiStage("import", "导入拷贝", "done", 2, 2)],
        ),
        system=MacSystemState(
            cpu_pct=18,
            mem_pct=34,
            cpu_history=[12, 14, 18] * 12,
            mem_history=[33, 34, 34] * 12,
            battery_pct=100,
            battery_charging=True,
        ),
        now=now,
    )
    payload = build_state_payload(snap, active_trigger=None, idle_sec=0)
    assert payload["tot"] == 103_013_718
    assert isinstance(payload["tot"], int)
    assert payload["zj"]["st"] == "idle"
    assert len(payload["ag"]) == 2
    assert payload["ag"][0] == {"n": "AGY", "s": "work"}
    assert payload["ag"][1] == {"n": "Codex", "s": "tools"}

    wire = b"J" + json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
    # Must stay well below HWCDC's 4096-byte RX buffer (and firmware's 2048-byte line buffer)
    assert len(wire) < 1024, f"JSON wire packet too large: {len(wire)}B"
    assert b"151" not in wire
    assert b"103013718" in wire


def test_midnight_rollover_resets_peak_and_single_instance_lock(tmp_path: Path):
    import os

    # 1. Midnight day rollover resets yesterday's peak instead of keeping max() forever
    col = AgentSpeedCollector(on_update=lambda _: None)
    col._apply_sqlite(
        today_str="2026-12-25",
        summary={"requests": 100, "input": 5_000_000, "output": 50_000, "cost_usd": 2.0, "peak_tok_s": 780.0, "top_source": "codex"},
    )
    assert col.state.today_peak_tok_s == 780.0
    col._apply_sqlite(
        today_str="2026-12-26",
        summary={"requests": 0, "input": 0, "output": 0, "cost_usd": 0.0, "peak_tok_s": 0.0, "top_source": ""},
    )
    assert col.state.today_peak_tok_s == 0.0
    assert col.state.today_total_tokens == 0

    # 2. Exclusive single-instance lock blocks a second concurrent daemon
    lock_file = tmp_path / "hub.lock"
    fd1 = acquire_instance_lock(lock_file)
    assert fd1 is not None
    fd2 = acquire_instance_lock(lock_file)
    assert fd2 is None
    os.close(fd1)
    fd3 = acquire_instance_lock(lock_file)
    assert fd3 is not None
    os.close(fd3)

    # 3. Corrupt JSON event file does not crash CodingAgentsCollector
    (tmp_path / "broken.json").write_text("{not valid json", encoding="utf-8")
    c = CodingAgentsCollector(on_update=lambda _: None, events_dir=tmp_path, consume_files=True)
    assert c.scan_events_once() is False
