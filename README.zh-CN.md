# Glance DIY — 原生 30–36 FPS ESP32-C3 桌搭双环领航仪

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![PlatformIO](https://img.shields.io/badge/ESP32--C3-PlatformIO%20%7C%20LovyanGFX-orange.svg)](firmware/platformio.ini)
[![Python 3.11+](https://img.shields.io/badge/macOS%20Hub-Python%203.11%2B-3776AB.svg)](host/pyproject.toml)

[English](README.md) | 简体中文

面向 **240×240 ST7789 ESP32-C3** 桌搭小屏（在 **Glance Box 1 / c3sd2** 上实测验证）的开源原生向量渲染固件与 macOS 轻量状态同步守护进程。

将 **Coding Agents**（Antigravity / Codex / Claude Code / Gemini CLI / Cursor / OpenCode 等）+ **[Agent Speed](https://github.com/zoefix/agent-speed)**（实时 `tok/s` 与当日精确全长整数 Token）+ **Mac 系统监控**（CPU / 内存波形 / 电量）+ 可选 **[闻君 WenJun / 知迹](https://github.com/PaulOctopusZLWB/wenjun)**（录音转写进度、DJI Mic 安全拔麦、权限提醒）整合到一块 240×240 小屏上。

> **免责声明**：本项目为独立的第三方开源 DIY 固件与宿主机同步工具，与原厂无隶属或背书关系。刷入自定义固件前请务必先执行 `scripts/backup-factory.sh` 备份原厂 4 MB 固件。

---

## 核心特性

- **ESP32-C3 原生 29–36 FPS 向量渲染引擎（`firmware/src/main.cpp`）**
  - `240×240` 16-bit RGB565 全屏双缓冲 `LGFX_Sprite`（`115.2 KB`，剩余堆内存 `~159 KB`）+ **60 MHz SPI DMA** 推送。
  - 预计算整型 LED 多边形查表（24 段双环 + 28 段整环），避开 ESP32-C3 RISC-V 软浮点圆弧开销。
  - 自研直写 RGB565 帧缓冲抗锯齿 VLW UTF-8 文字渲染器；5 套字号在本地编译时自动生成，仓库不捆绑任何专有操作系统字体文件。
  - 实测真机帧率：**29–36 FPS**（活跃双环 `31.7 FPS`、滚轮入账 `29.5 FPS`、系统待机 `29.1 FPS`、离坞时钟 `36.4 FPS`、完成触发 `32.6 FPS`），USB 同步 RTT **`6.4 ms`**。
- **高刷新率机械滚轮今日 Token 计数器**
  - 以精确完整整数显示当日 `input + output` 总 Token（不使用 `k`/`M` 缩写或科学计数法），流式生成时连续跳字，SQLite 落盘入账时触发多位数级联滚轮与金边高亮。
- **雷雳拓展坞热插拔无感切换**
  - Mac 离坞断连超过 `6.5 s` 自动切入 36 FPS **离坞待机时钟**（基于最后同步时间戳 + `millis()` 本地走时，配动态沙漏与最后同步的今日 Token）；Mac 插回拓展坞约 `1 s` 内自动重连恢复实时遥测，兼容 `/dev/cu.usbmodem*` 端口变化。
- **macOS 轻量 JSON 状态中枢（`host/glance_hub/`）**
  - 仅通过 USB-CDC 发送 `~350–500 B` 紧凑 JSON 行（`J{...}\n`），不传输图片帧；采用非复位 POSIX termios 参数，连接/重连不触发 ESP32 重启。
  - 零子进程 Mach 内核探针采集 Mac CPU / 内存（36 点波形）+ `pmset` 电量。
  - 可选对接 [闻君 WenJun / 知迹](https://github.com/PaulOctopusZLWB/wenjun) 本地 SSE（`:8765`），常态隐藏历史积压计数，仅在实时转写、DJI Mic 可安全拔麦、刚完成转写或权限受限时提示；未部署该服务时自动静默，也可通过 `--no-zhiji` 显式关闭。

---

## 界面模式

| 模式 | 触发条件 | 展示内容 |
| --- | --- | --- |
| **双环主界面** | Agent 生成/调用工具或实时转写中 | 24 段测速弧 / 紫色工具彗星、52 px 实时 `tok/s`、全长整数机械滚轮 Token、60 s 速率波形、当日峰值与费用、智能底栏（转写 5 阶段进度 / 可拔麦 / CPU & MEM 负载条） |
| **系统监控待机屏** | 在坞且空闲 `>= 180 s` | 日期星期、电池图标、52 px 时钟 + 丝滑秒进度条、CPU / 内存双波形卡片、今日全长整数 Token 卡片 |
| **离坞独立时钟** | 断开 USB 心跳 `> 6.5 s` | 28 段 360° 秒针彗星环、52 px 时钟、动态沙漏、最后同步的今日 Token |
| **事件触发与提醒** | 状态边沿切换（完成 / 可拔麦 / 等你批准 / 等你回答 / 异常） | 扩散波纹、背光 PWM 呼吸双闪、30 px 半米可读标题；持久提醒按 7 s 提醒 / 3 s 驾驶舱轮播 |

---

## 硬件引脚（ESP32-C3 / Glance Box 1）

| 信号 | GPIO | 说明 |
| --- | --- | --- |
| 背光 PWM（`BL`） | `GPIO 1` | 高电平有效，5 kHz 8-bit LEDC |
| LCD `DC` | `GPIO 2` | 支持串口 `!p1` / `!p2` 切换并 `!save` 写入 NVS |
| SPI2 `SCLK` | `GPIO 3` | 60 MHz，`SPI_MODE3` |
| SPI2 `MOSI` | `GPIO 5` | 3-wire SPI（`MISO = -1`） |
| LCD `RST` | `GPIO 6` | 支持串口 `!p1` / `!p2` 切换 |
| LCD `CS` | `-1`（接地） | 板载直接拉低 |
| 屏幕面板 | ST7789 | `240×240`，`rotation=0`，`invert=true`，`rgb_order=false`（BGR） |

如使用其他 ESP32-C3 ST7789 开发板且存在方向、反色、RGB/BGR 顺序或 DC/RST 引脚差异，无需重编固件，直接用 `scripts/calibrate.py` 实时校准并 `!save` 保存到 NVS 即可。

---

## 快速开始

### 环境依赖

- **固件构建**：[PlatformIO CLI](https://platformio.org/)（`pio`）以及带 `Pillow` 的 Python（或直接安装 [`uv`](https://docs.astral.sh/uv/)）。
- **macOS 守护进程**：macOS 13+、Python 3.11+、[`uv`](https://docs.astral.sh/uv/)。

### 1. 先备份原厂 4 MB 固件（强烈建议）

刷入自定义固件前先完整备份 Flash，随时可无损恢复：

```bash
bash scripts/backup-factory.sh
```

> 备份文件保存在 `backups/` 目录且已被 `.gitignore` 忽略。**切勿将备份 `.bin` 提交或分享到公网**，其中包含原厂固件及本机 NVS 配置（如 Wi-Fi 信息）。

### 2. 编译并刷入 ESP32-C3 固件

为避免再分发操作系统专有字体（如 macOS `SF Mono` / `PingFang SC`），仓库不提交 `firmware/src/fonts/font_*.h`。执行 `pio run` 时，PlatformIO pre-build 钩子（`firmware/scripts/pio_gen_fonts.py`）会自动调用 `scripts/gen_vlw_fonts.py` 从本机系统字体生成所需 VLW 头文件：

```bash
cd firmware
pio run -t upload
```

如需手动指定开源字体（例如在 Linux / Windows / macOS 使用 JetBrains Mono + Noto Sans SC）：

```bash
GLANCE_MONO_FONT=/path/to/JetBrainsMono-Bold.ttf \
GLANCE_CJK_FONT=/path/to/NotoSansSC-Bold.otf \
uv run --with pillow python3 scripts/gen_vlw_fonts.py
```

若本机连接了多个串口设备，可显式指定端口：

```bash
pio run -t upload --upload-port /dev/cu.usbmodemXXXX
```

### 3. 安装并启动 macOS 状态守护进程

```bash
cd host
uv sync

# 前台调试运行（如未运行闻君/知迹，可附加 --no-zhiji）
uv run glance-hub run
```

安装为登录自启常驻服务（`com.glance-diy.hub`，自动适配当前仓库路径并支持拓展坞热插拔重连）：

```bash
bash scripts/install-launchagent.sh
```

可选：同时配置 [Agent Speed](https://github.com/zoefix/agent-speed) 保活服务（需在 Agent Speed 中开启 **Settings -> API -> Local Network**）：

```bash
bash scripts/install-agentspeed-agent.sh
```

### 4. 常用命令与实时预览

```bash
# 查看当前今日 Token 精确整数与可选闻君/知迹状态
host/.venv/bin/glance-hub status

# 在亮屏状态下预览各类 30+ FPS 动效与界面（8 秒后自动恢复实时态）
host/.venv/bin/glance-hub demo deposit     # 模拟 +184,329 Token 入账机械滚轮
host/.venv/bin/glance-hub demo agent_done  # Coding Agent 完成动效
host/.venv/bin/glance-hub demo zhiji_done  # 录音转写完成动效
host/.venv/bin/glance-hub demo mic_eject   # DJI Mic 可安全拔麦动效
host/.venv/bin/glance-hub demo wait        # 等你批准提醒动效
host/.venv/bin/glance-hub demo standby     # 系统监控待机屏
host/.venv/bin/glance-hub demo unplugged   # 离坞独立时钟 + 动态沙漏
host/.venv/bin/glance-hub demo live        # 立即返回实时监控

# 查看实时帧率/耗时/内存或调整屏幕校准参数
python3 scripts/calibrate.py '!info'
python3 scripts/calibrate.py '!r0' '!i1' '!o0' '!save'
```

### 5. 一键无损刷回原厂固件

```bash
bash scripts/restore-factory.sh
```

---

## USB-CDC 串口协议（跨平台可扩展）

固件通过 USB-CDC（`115200` 波特率、换行分隔 UTF-8）接收单行协议，Linux / Windows 用户也可用任意语言推送状态：

- **状态帧**：以 `J` 开头的紧凑 JSON 行（`J{...}\n`），设备返回 `OK\n`。主要字段：`ts`（UTC 秒）、`tz`（时区偏移秒）、`br`/`sbr`（活跃/待机亮度）、`idle`（空闲秒数）、`tok`（实时 `tok/s`）、`peak`（当日峰值）、`cost`（费用估算）、`tot`（当日全长整数 Token）、`ph`（`gen`/`tools`/`idle`）、`ag`（最多 2 个 Agent 状态）、`sh`/`ch`/`mh`（0–100 波形数组）、`cpu`/`mem`/`bat`/`chg`、`zj`（可选音频状态）、`tr`（事件触发）。
- **控制指令**：`PING`、`!info`、`!demo <模式>`、`!p1`/`!p2`、`!r0`..`!r3`、`!i0`/`!i1`、`!o0`/`!o1`、`!n0`/`!n1`、`!b0`..`!b255`、`!save`。
- **Coding Agent 事件文件**：任意工具可向 `~/.config/glance/events/*.json` 写入事件 JSON（含 `id`、`source`、`project`、`title`、`kind`、`action`、`at`），守护进程自动消费并归并优先级。

---

## 测试与验证

```bash
# 运行 Host 单元测试
cd host && uv run --extra dev pytest -v

# 验证 ESP32-C3 固件编译（缺少字体头文件时自动生成）
cd firmware && pio run
```

## 开源协议

基于 [MIT License](LICENSE) 开源。
