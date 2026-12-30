# Glance DIY — Native 30–36 FPS ESP32-C3 Coding Agent & Telemetry Cockpit

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![PlatformIO](https://img.shields.io/badge/ESP32--C3-PlatformIO%20%7C%20LovyanGFX-orange.svg)](firmware/platformio.ini)
[![Python 3.11+](https://img.shields.io/badge/macOS%20Hub-Python%203.11%2B-3776AB.svg)](host/pyproject.toml)

English | [简体中文](README.zh-CN.md)

Custom native vector firmware and a lightweight macOS USB-CDC telemetry hub for **240×240 ST7789 ESP32-C3** desktop mini displays (tested on **Glance Box 1 / c3sd2**).

Instead of streaming slow host-rendered JPEG frames over serial, the Mac host sends compact `~350–500 B` JSON state lines (`J{...}\n`) at 1–4 Hz while the ESP32-C3 renders every animation, arc, sparkline, and rolling odometer natively at **29–36 FPS**.

> **Disclaimer**: This is an independent, unofficial open-source DIY project and is not affiliated with or endorsed by the original hardware manufacturer. Always back up your stock 4 MB flash image before flashing custom firmware.

---

## Features

- **Native 29–36 FPS Vector Engine (`firmware/src/main.cpp`)**
  - Full-screen `240×240` 16-bit RGB565 `LGFX_Sprite` double buffer (`115.2 KB`, `~159 KB` free heap) pushed over **60 MHz SPI DMA**.
  - Precomputed integer LED quad LUTs (`g_chrono_leds[24]`, `g_full_leds[28]`) avoiding soft-float arc drawing on RISC-V RV32IMC.
  - Direct RGB565 framebuffer alpha-blended VLW UTF-8 text blitter with 5 anti-aliased fonts generated locally at build time.
  - Measured on-device frame rates: active cockpit **31.7 FPS**, deposit odometer roll **29.5 FPS**, system standby **29.1 FPS**, unplugged clock **36.4 FPS**, trigger alerts **32.6 FPS**; USB sync RTT **6.4 ms**.
- **Full-Integer Mechanical Odometer for Today's Tokens**
  - Displays today's exact `input + output` token total as an un-abbreviated comma-separated integer (never `k`/`M` or scientific notation), ticking live while streaming and cascading smoothly on SQLite settlement.
- **Seamless Thunderbolt Dock Hot-Plug**
  - Unplugging the Mac for `> 6.5 s` switches automatically to a 36 FPS standalone ambient clock (tracked locally via last synced timestamp + `millis()`), animated hourglass, and last synced daily token count. Re-docking reconnects in `~1 s` even if `/dev/cu.usbmodem*` changes.
- **Unified macOS Telemetry Hub (`host/glance_hub/`)**
  - **Coding Agents**: Reads hook events from `~/.config/glance/events/*.json` (Antigravity, Claude Code, Codex, Gemini CLI, Cursor, OpenCode, etc.) and synthesizes active sessions from Agent Speed.
  - **Agent Speed**: Subscribes to [Agent Speed](https://github.com/zoefix/agent-speed) Local Network WebSocket (`/v1/stream`) and reads `history.sqlite` strictly read-only for daily totals, peak `tok/s`, and estimated cost.
  - **Mac System Stats**: Zero-subprocess macOS Mach kernel probes (`host_statistics` / `host_statistics64`) for live CPU & Memory 36-point waveforms, plus `pmset` battery telemetry.
  - **Optional Audio / Recorder Integration**: Subscribes to local [WenJun (闻君)](https://github.com/PaulOctopusZLWB/wenjun) SSE (`/api/tray/events`) for live transcription stage progress, DJI Mic safe-to-eject alerts, and permission prompts — gracefully omitted when not running or disabled via `--no-zhiji`.

---

## Screen Modes

| Mode | Trigger Condition | Highlights |
| --- | --- | --- |
| **Chrono Cockpit** | Active generation, tool calls, or audio transcription | 24-LED speed tachometer / violet tool comet, 52 px `tok/s`, full-integer rolling token odometer, 60 s sparkline, peak & cost, smart bottom dock (transcription progress / Mic eject / CPU & MEM bars) |
| **System Standby** | Docked & idle `>= 180 s` | Date/weekday, battery icon, 52 px clock + smooth seconds bar, dual live CPU & Memory waveform card, full-integer daily token card |
| **Unplugged Clock** | No USB heartbeat `> 6.5 s` | 28-LED 360° sweeping seconds ring, 52 px standalone clock, animated hourglass, last synced daily token total |
| **Triggers & Alerts** | Edge transitions (`agent_done`, `zhiji_done`, `mic_eject`, `wait`, `quest`, `err`, `blocked`) | Shockwave rings, PWM backlight double-pulse, 30 px 0.5 m legible headline; persistent attention alerts cycle 7 s alert / 3 s cockpit |

---

## Hardware Pinout (ESP32-C3 / Glance Box 1)

| Signal | GPIO | Notes |
| --- | --- | --- |
| Backlight PWM (`BL`) | `GPIO 1` | Active-high, 5 kHz 8-bit LEDC |
| LCD `DC` | `GPIO 2` | Configurable via `!p1` / `!p2` and persisted to NVS (`!save`) |
| SPI2 `SCLK` | `GPIO 3` | 60 MHz, `SPI_MODE3` |
| SPI2 `MOSI` | `GPIO 5` | 3-wire SPI (`MISO = -1`) |
| LCD `RST` | `GPIO 6` | Configurable via `!p1` / `!p2` |
| LCD `CS` | `-1` (GND) | Tied to ground on board |
| Panel | ST7789 | `240×240`, `rotation=0`, `invert=true`, `rgb_order=false` (BGR) |

If your ESP32-C3 ST7789 board uses different rotation, color inversion, RGB order, or swapped DC/RST pins, you can tune it live over serial without recompiling via `scripts/calibrate.py`.

---

## Quick Start

### Prerequisites

- **Firmware**: [PlatformIO CLI](https://platformio.org/) (`pio`) and Python with `Pillow` (or [`uv`](https://docs.astral.sh/uv/)).
- **Host Hub**: macOS 13+, Python 3.11+, [`uv`](https://docs.astral.sh/uv/).

### 1. Back Up Your Stock 4 MB Firmware (Recommended First Step)

Before flashing, dump the original 4 MB flash image so you can restore the device at any time:

```bash
bash scripts/backup-factory.sh
```

> Backups are stored in `backups/` and excluded by `.gitignore` — **never commit or share** your backup `.bin` file because it contains factory firmware and device NVS data (such as Wi-Fi credentials).

### 2. Build & Flash ESP32-C3 Firmware

To avoid redistributing proprietary OS fonts (such as Apple SF Mono / PingFang SC), `firmware/src/fonts/font_*.h` headers are **not committed** to Git. A PlatformIO pre-build hook (`firmware/scripts/pio_gen_fonts.py`) automatically invokes `scripts/gen_vlw_fonts.py` to generate them from your local system fonts on the first build.

```bash
cd firmware
pio run -t upload
```

To use specific local TTF/OTF/TTC fonts (e.g., JetBrains Mono + Noto Sans SC on Linux/Windows/macOS):

```bash
GLANCE_MONO_FONT=/path/to/JetBrainsMono-Bold.ttf \
GLANCE_CJK_FONT=/path/to/NotoSansSC-Bold.otf \
uv run --with pillow python3 scripts/gen_vlw_fonts.py
```

If PlatformIO cannot auto-detect the serial port, pass it explicitly:

```bash
pio run -t upload --upload-port /dev/cu.usbmodemXXXX
```

### 3. Install & Start the macOS Host Hub

```bash
cd host
uv sync

# Foreground run (add --no-zhiji if you do not run WenJun/ZhiJi on :8765)
uv run glance-hub run
```

To install as a persistent macOS `LaunchAgent` (`com.glance-diy.hub`, auto-starts on login and survives dock hot-plug):

```bash
bash scripts/install-launchagent.sh
```

Optional: keep [Agent Speed](https://github.com/zoefix/agent-speed) running with a LaunchAgent as well (enable **Settings -> API -> Local Network** in Agent Speed):

```bash
bash scripts/install-agentspeed-agent.sh
```

### 4. Inspect Status, Preview Animations & Calibrate

```bash
# Print live full-integer token summary and optional WenJun/ZhiJi state
host/.venv/bin/glance-hub status

# Preview 30+ FPS screens & animations live (auto-returns to live state after 8s)
host/.venv/bin/glance-hub demo deposit     # Simulated +184,329 token odometer roll
host/.venv/bin/glance-hub demo agent_done  # Coding Agent completion celebration
host/.venv/bin/glance-hub demo zhiji_done  # Audio transcription completion
host/.venv/bin/glance-hub demo mic_eject   # DJI Mic safe-to-eject cue
host/.venv/bin/glance-hub demo wait        # Approval-needed alert
host/.venv/bin/glance-hub demo standby     # Docked system standby (CPU/MEM waveforms)
host/.venv/bin/glance-hub demo unplugged   # Unplugged standalone clock + hourglass
host/.venv/bin/glance-hub demo live        # Return to live telemetry immediately

# Query FPS/heap/render profiler or calibrate panel settings (persisted to NVS with !save)
python3 scripts/calibrate.py '!info'
python3 scripts/calibrate.py '!r0' '!i1' '!o0' '!save'
```

### 5. Restore Stock Firmware

```bash
bash scripts/restore-factory.sh
```

---

## USB-CDC Serial Protocol (Platform-Agnostic)

The ESP32-C3 firmware listens on USB-CDC (`115200` baud, newline-delimited UTF-8). Non-macOS users can drive the display directly from any language by sending JSON lines prefixed with `J`:

```text
J{"ts":1766678400,"tz":28800,"br":195,"sbr":58,"idle":0,"tok":186.4,"peak":432,"cost":2.68,"tot":12345678,"ph":"gen","ag":[{"n":"AGY","s":"work"},{"n":"Codex","s":"tools"}],"sh":[12,34,68,92],"cpu":24,"mem":48,"ch":[20,24],"mh":[47,48],"bat":95,"chg":1,"zj":{"st":"idle","lbl":"","pct":0,"eta":"","seg":""}}\n
```

The device replies `OK\n` on valid packets (or `ERR JSON ...\n`).

| Command | Effect |
| --- | --- |
| `PING` | Replies `PONG` |
| `!info` | Replies measured `fps`, `draw`/`push`/`arc`/`odo` ms, `heap`, active `mode`, and `bl` |
| `!demo <name>` | Triggers 8 s preview (`deposit`, `agent_done`, `zhiji_done`, `mic_eject`, `wait`, `standby`, `unplugged`, `live`) |
| `!p1` / `!p2` | Switch LCD `DC`/`RST` pin mapping (`2/6` vs `6/2`) |
| `!r0`..`!r3` | Set screen rotation (`0`–`3`) |
| `!i0` / `!i1` | Panel color inversion off/on |
| `!o0` / `!o1` | Panel BGR / RGB color order |
| `!n0` / `!n1` | Backlight PWM normal / inverted |
| `!b0`..`!b255` | Set active brightness |
| `!save` | Persist current display calibration to NVS (`glancediy`) |

### Coding Agent Event Hook Format

Any agent or script can drop a JSON file into `~/.config/glance/events/*.json` (automatically consumed by `glance-hub`):

```json
{
  "id": "session-1",
  "source": "claude",
  "project": "my-app",
  "title": "Refactor parser",
  "kind": "working",
  "action": "Running tools",
  "at": 1766678400
}
```

Supported `kind` values: `working`, `waiting`, `question`, `error`, `done`, `idle`, `end`.

---

## Development & Tests

```bash
# Host unit tests
cd host && uv run --extra dev pytest -v

# Firmware build check (auto-generates local fonts if absent)
cd firmware && pio run
```

## Project Structure

```text
.
├── firmware/
│   ├── platformio.ini            # ESP32-C3 PlatformIO config + pre-build font hook
│   ├── scripts/pio_gen_fonts.py  # Auto-generates local VLW headers on first build
│   └── src/
│       ├── main.cpp              # 30–36 FPS native LovyanGFX vector engine & USB JSON parser
│       └── fonts/                # Local generated font_*.h output (gitignored)
├── host/
│   ├── pyproject.toml            # Python package metadata (glance-hub CLI)
│   ├── glance_hub/
│   │   ├── main.py               # Async daemon, JSON payload builder & CLI
│   │   ├── models.py             # Shared state dataclasses
│   │   ├── transport.py          # Non-resetting POSIX termios USB-CDC hot-plug transport
│   │   ├── triggers.py           # Edge-triggered celebration & alert state machine
│   │   └── sources/
│   │       ├── agent_speed.py    # Agent Speed LAN WebSocket + read-only SQLite
│   │       ├── coding_agents.py  # ~/.config/glance/events/*.json + Agent Speed merge
│   │       ├── system_stats.py   # Zero-subprocess macOS Mach CPU/MEM + pmset battery
│   │       └── zhiji.py          # Optional WenJun/ZhiJi SSE collector (:8765)
│   └── tests/test_hub.py         # Pytest unit tests
├── scripts/
│   ├── backup-factory.sh         # Dump 4 MB stock flash + SHA-256 before modding
│   ├── restore-factory.sh        # Verify checksum & restore 4 MB stock flash
│   ├── gen_vlw_fonts.py          # Cross-platform VLW PROGMEM font header generator
│   ├── calibrate.py              # Interactive serial calibration & profiler tool
│   ├── install-launchagent.sh    # Install com.glance-diy.hub macOS LaunchAgent
│   └── install-agentspeed-agent.sh
└── backups/                      # Local-only flash dumps (gitignored)
```

## License

Released under the [MIT License](LICENSE).
