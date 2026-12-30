#include <Arduino.h>
#include <ArduinoJson.h>
#include <Preferences.h>
#include <LovyanGFX.hpp>
#include <esp_task_wdt.h>
#include <math.h>
#include <time.h>

#include "fonts/font_num_52.h"
#include "fonts/font_mono_20.h"
#include "fonts/font_mono_16.h"
#include "fonts/font_cjk_18.h"
#include "fonts/font_cjk_30.h"

// =============================================================================
// Glance DIY Native 35+ FPS Firmware for ESP32-C3 (c3sd2, 240x240 ST7789)
//
// Verified hardware parameters for Glance Box 1 (ESP32-C3 / c3sd2, 240x240 ST7789):
//   GPIO 1 = Backlight PWM (active-high, 5kHz 8-bit LEDC)
//   GPIO 3 = SPI2 SCLK
//   GPIO 5 = SPI2 MOSI
//   GPIO 2 = LCD DC
//   GPIO 6 = LCD RST
//   CS     = -1 (tied to GND, SPI_MODE3 required, 60 MHz SPI DMA)
//   Panel  = 240x240 ST7789, rotation=0, invert=true, rgb_order=false (BGR)
// =============================================================================

static constexpr int      PIN_BL            = 1;
static constexpr int      PIN_SCLK          = 3;
static constexpr int      PIN_MOSI          = 5;
static constexpr uint32_t HOST_OFFLINE_MS   = 6500;   // Unplugged from dock threshold
static constexpr uint32_t STANDBY_IDLE_SEC  = 180;    // Docked idle -> system standby
static constexpr uint32_t FRAME_TARGET_MS   = 16;     // Up to 60 FPS ceiling
static constexpr int      MAX_HIST          = 36;
static constexpr int      MAX_LINE_BUF      = 2048;

// Precomputed integer LED segment polygons (eliminates soft-float fillArc on RV32IMC!)
struct LedQuad {
  int16_t x0, y0, x1, y1, x2, y2, x3, y3;  // inner-start, outer-start, outer-end, inner-end
  float   mid_deg;
};
static LedQuad g_chrono_leds[24];
static LedQuad g_full_leds[28];

static void initLedLuts() {
  // 24-LED open-bottom Chrono tachometer arc (148 deg clockwise to 32 deg, 244 deg sweep)
  {
    static constexpr float START_DEG = 148.0f;
    static constexpr float SWEEP_DEG = 244.0f;
    static constexpr float STEP_DEG  = SWEEP_DEG / 24.0f;
    static constexpr float SEG_SPAN  = 6.8f;
    static constexpr float R_IN      = 104.0f;
    static constexpr float R_OUT     = 115.0f;
    for (int i = 0; i < 24; ++i) {
      float a0 = START_DEG + i * STEP_DEG + (STEP_DEG - SEG_SPAN) * 0.5f;
      float a1 = a0 + SEG_SPAN;
      float r0 = a0 * (float)M_PI / 180.0f;
      float r1 = a1 * (float)M_PI / 180.0f;
      g_chrono_leds[i].x0 = (int16_t)roundf(120.0f + R_IN  * cosf(r0));
      g_chrono_leds[i].y0 = (int16_t)roundf(120.0f + R_IN  * sinf(r0));
      g_chrono_leds[i].x1 = (int16_t)roundf(120.0f + R_OUT * cosf(r0));
      g_chrono_leds[i].y1 = (int16_t)roundf(120.0f + R_OUT * sinf(r0));
      g_chrono_leds[i].x2 = (int16_t)roundf(120.0f + R_OUT * cosf(r1));
      g_chrono_leds[i].y2 = (int16_t)roundf(120.0f + R_OUT * sinf(r1));
      g_chrono_leds[i].x3 = (int16_t)roundf(120.0f + R_IN  * cosf(r1));
      g_chrono_leds[i].y3 = (int16_t)roundf(120.0f + R_IN  * sinf(r1));
      g_chrono_leds[i].mid_deg = fmodf(a0 + SEG_SPAN * 0.5f, 360.0f);
    }
  }
  // 28-LED full 360-deg ring
  {
    static constexpr float STEP_DEG = 360.0f / 28.0f;
    static constexpr float SEG_SPAN = 9.0f;
    static constexpr float R_IN     = 106.0f;
    static constexpr float R_OUT    = 115.0f;
    for (int i = 0; i < 28; ++i) {
      float a0 = 270.0f + i * STEP_DEG + (STEP_DEG - SEG_SPAN) * 0.5f;
      float a1 = a0 + SEG_SPAN;
      float r0 = a0 * (float)M_PI / 180.0f;
      float r1 = a1 * (float)M_PI / 180.0f;
      g_full_leds[i].x0 = (int16_t)roundf(120.0f + R_IN  * cosf(r0));
      g_full_leds[i].y0 = (int16_t)roundf(120.0f + R_IN  * sinf(r0));
      g_full_leds[i].x1 = (int16_t)roundf(120.0f + R_OUT * cosf(r0));
      g_full_leds[i].y1 = (int16_t)roundf(120.0f + R_OUT * sinf(r0));
      g_full_leds[i].x2 = (int16_t)roundf(120.0f + R_OUT * cosf(r1));
      g_full_leds[i].y2 = (int16_t)roundf(120.0f + R_OUT * sinf(r1));
      g_full_leds[i].x3 = (int16_t)roundf(120.0f + R_IN  * cosf(r1));
      g_full_leds[i].y3 = (int16_t)roundf(120.0f + R_IN  * sinf(r1));
      g_full_leds[i].mid_deg = fmodf(a0 + SEG_SPAN * 0.5f, 360.0f);
    }
  }
}

static inline void drawLedQuad(LGFX_Sprite& g, const LedQuad& q, uint32_t col) {
  g.fillTriangle(q.x0, q.y0, q.x1, q.y1, q.x2, q.y2, col);
  g.fillTriangle(q.x0, q.y0, q.x2, q.y2, q.x3, q.y3, col);
}

// 24-bit RGB888 palette (explicit uint32_t so LovyanGFX always uses convert_rgb888, never rgb565!)
static constexpr uint32_t COL_BG          = 0x000000u;
static constexpr uint32_t COL_CARD        = 0x101624u;
static constexpr uint32_t COL_CARD_HI     = 0x172136u;
static constexpr uint32_t COL_CARD_CYAN   = 0x0C1D2Cu;
static constexpr uint32_t COL_CARD_GREEN  = 0x0A2419u;
static constexpr uint32_t COL_GRID        = 0x1A2336u;
static constexpr uint32_t COL_BORDER      = 0x253450u;
static constexpr uint32_t COL_TRACK       = 0x192233u;
static constexpr uint32_t COL_TEXT_PRI    = 0xF5F8FFu;
static constexpr uint32_t COL_TEXT_SEC    = 0x9BB0CEu;
static constexpr uint32_t COL_TEXT_DIM    = 0x647896u;
static constexpr uint32_t COL_CYAN        = 0x2AE6FFu;
static constexpr uint32_t COL_EMERALD     = 0x2AF28Fu;
static constexpr uint32_t COL_AMBER       = 0xFFB02Eu;
static constexpr uint32_t COL_CORAL       = 0xFF4D64u;
static constexpr uint32_t COL_PINK        = 0xFF5CA8u;
static constexpr uint32_t COL_VIOLET      = 0xA86BFFu;
static constexpr uint32_t COL_GOLD        = 0xFFCC33u;

struct DisplayConfig {
  uint8_t dc        = 2;
  uint8_t rst       = 6;
  uint8_t rotation  = 0;
  uint8_t invert    = 1;
  uint8_t rgb_order = 0;
  uint8_t bl_invert = 0;
};

struct AgentSlot {
  char name[14]  = {0};
  char state[10] = {0};  // work, tools, wait, quest, err, done, idle
};

struct HubState {
  // Time sync (enables accurate local clock while unplugged from Thunderbolt dock)
  int64_t  sync_utc_sec  = 0;
  int32_t  tz_offset_sec = 28800;
  uint32_t sync_ms       = 0;
  bool     has_time      = false;

  // Brightness & idle
  uint8_t  active_br     = 195;
  uint8_t  standby_br    = 58;
  uint32_t idle_sec      = 0;

  // Agent Speed & Today Totals
  float    tok_s         = 0.0f;
  int32_t  peak_tok_s    = 0;
  float    cost_usd      = 0.0f;
  int64_t  today_tokens  = 0;
  char     phase[10]     = "idle";  // gen, tools, idle

  // Up to 2 Coding Agents
  uint8_t   agent_count  = 0;
  AgentSlot agents[2];

  // Sparkline & Mac System Stats (0..100 scaled)
  uint8_t  speed_hist[MAX_HIST] = {0};
  uint8_t  speed_hist_n         = 0;
  uint8_t  cpu_pct              = 0;
  uint8_t  mem_pct              = 0;
  uint8_t  cpu_hist[MAX_HIST]   = {0};
  uint8_t  cpu_hist_n           = 0;
  uint8_t  mem_hist[MAX_HIST]   = {0};
  uint8_t  mem_hist_n           = 0;
  int8_t   bat_pct              = -1;
  bool     bat_chg              = false;

  // ZhiJi real-time state (NO historical backlog count)
  char     zj_state[10]  = "idle";  // idle, work, eject, blocked, off
  char     zj_label[32]  = {0};
  uint8_t  zj_pct        = 0;
  char     zj_eta[12]    = {0};
  char     zj_segs[8]    = {0};     // 5 chars: d/r/p

  // Active Trigger
  uint32_t trig_seq      = 0;
  char     trig_kind[16] = {0};     // agent_done, zhiji_done, mic_eject, wait, quest, err, blocked
  char     trig_title[40]= {0};
  char     trig_sub[48]  = {0};
  char     trig_badge[24]= {0};
  uint8_t  trig_pct      = 0;
  bool     trig_alt      = false;   // Persistent alert cycles 7s alert <-> 3s cockpit
};

// Hardware & LovyanGFX objects
class LGFX_GlanceC3 : public lgfx::LGFX_Device {
  lgfx::Panel_ST7789 _panel;
  lgfx::Bus_SPI      _bus;

public:
  void configure(const DisplayConfig& c) {
    {
      auto cfg = _bus.config();
      cfg.spi_host    = SPI2_HOST;
      cfg.spi_mode    = 3;
      cfg.freq_write  = 60000000;  // 60 MHz SPI DMA
      cfg.freq_read   = 16000000;
      cfg.spi_3wire   = true;
      cfg.use_lock    = true;
      cfg.dma_channel = SPI_DMA_CH_AUTO;
      cfg.pin_sclk    = PIN_SCLK;
      cfg.pin_mosi    = PIN_MOSI;
      cfg.pin_miso    = -1;
      cfg.pin_dc      = c.dc;
      _bus.config(cfg);
      _panel.setBus(&_bus);
    }
    {
      auto cfg = _panel.config();
      cfg.pin_cs           = -1;
      cfg.pin_rst          = c.rst;
      cfg.pin_busy         = -1;
      cfg.panel_width      = 240;
      cfg.panel_height     = 240;
      cfg.memory_width     = 240;
      cfg.memory_height    = 320;
      cfg.offset_x         = 0;
      cfg.offset_y         = 0;
      cfg.offset_rotation  = 0;
      cfg.dummy_read_pixel = 8;
      cfg.dummy_read_bits  = 1;
      cfg.readable         = false;
      cfg.invert           = (c.invert != 0);
      cfg.rgb_order        = (c.rgb_order != 0);
      cfg.dlen_16bit       = false;
      cfg.bus_shared       = false;
      _panel.config(cfg);
    }
    setPanel(&_panel);
    init();
    setRotation(c.rotation);
  }
};

static Preferences         prefs;
static DisplayConfig       g_cfg;
static LGFX_GlanceC3*      lcd = nullptr;
static LGFX_Sprite*        spr = nullptr;
static bool                g_sprite_full = false;

// Static pre-loaded smooth VLW fonts (zero per-frame heap allocation)
static lgfx::PointerWrapper g_wrap_num52(FONT_NUM_52, sizeof(FONT_NUM_52));
static lgfx::PointerWrapper g_wrap_mono20(FONT_MONO_20, sizeof(FONT_MONO_20));
static lgfx::PointerWrapper g_wrap_mono16(FONT_MONO_16, sizeof(FONT_MONO_16));
static lgfx::PointerWrapper g_wrap_cjk18(FONT_CJK_18, sizeof(FONT_CJK_18));
static lgfx::PointerWrapper g_wrap_cjk30(FONT_CJK_30, sizeof(FONT_CJK_30));

static lgfx::VLWfont g_f_num52;
static lgfx::VLWfont g_f_mono20;
static lgfx::VLWfont g_f_mono16;
static lgfx::VLWfont g_f_cjk18;
static lgfx::VLWfont g_f_cjk30;

struct FastFont {
  const uint8_t*       raw;
  const lgfx::VLWfont* vlw;
};

static const FastFont g_ff_num52  = { FONT_NUM_52,  &g_f_num52  };
static const FastFont g_ff_mono20 = { FONT_MONO_20, &g_f_mono20 };
static const FastFont g_ff_mono16 = { FONT_MONO_16, &g_f_mono16 };
static const FastFont g_ff_cjk18  = { FONT_CJK_18,  &g_f_cjk18  };
static const FastFont g_ff_cjk30  = { FONT_CJK_30,  &g_f_cjk30  };

static bool g_fb_swapped = true;  // Auto-detected from live sprite buffer at init!

static int fastTextWidth(const FastFont& ff, const char* s);
static void fastDrawText(LGFX_Sprite& spr_ref, const FastFont& ff, const char* s,
                         int cx, int cy, uint32_t fg_rgb888, uint8_t datum,
                         int clip_x0 = 0, int clip_y0 = 0, int clip_x1 = 239, int clip_y1 = 239);

// Runtime state & smooth animation accumulators
static HubState g_st;
static bool     g_host_online     = false;
static uint32_t g_last_pkt_ms     = 0;
static uint32_t g_last_trig_seq   = 0;
static uint32_t g_trig_start_ms   = 0;
static uint32_t g_flash_start_ms  = 0;
static bool     g_flash_active    = false;

static float    g_disp_tok        = 0.0f;
static double   g_disp_tot        = 0.0;
static double   g_roll_from_tot   = 0.0;
static double   g_roll_to_tot     = 0.0;
static uint32_t g_roll_start_ms   = 0;
static uint32_t g_roll_dur_ms     = 0;
static double   g_tot_vel         = 0.0;   // Instantaneous tokens/sec rolling speed
static uint32_t g_surge_glow_ms   = 0;     // Golden "入账" flash timer
static float    g_disp_zj_pct     = 0.0f;
static float    g_cur_br          = 185.0f;
static uint8_t  g_applied_br      = 255;

// Demo / force mode override (for local testing via !demo)
static char     g_force_mode[16]  = {0};
static uint32_t g_force_until_ms  = 0;

// Serial line accumulator (non-blocking)
static char     g_line_buf[MAX_LINE_BUF];
static size_t   g_line_len        = 0;

// FPS & microsecond profiler telemetry
static uint32_t g_fps_frames      = 0;
static uint32_t g_fps_window_ms   = 0;
static float    g_measured_fps    = 0.0f;
static uint32_t g_prof_draw_us    = 0;
static uint32_t g_prof_push_us    = 0;
static uint32_t g_prof_arc_us     = 0;
static uint32_t g_prof_odo_us     = 0;
static const char* g_cur_screen   = "boot";

// Weekday Chinese strings (tm_wday: 0=Sunday .. 6=Saturday)
static const char* const WEEKDAYS_CN[7] = {
  "周日", "周一", "周二", "周三", "周四", "周五", "周六"
};

// =============================================================================
// Color & Math Helpers
// =============================================================================
static inline uint32_t blendRgb888(uint32_t a, uint32_t b, float t) {
  if (t <= 0.0f) return a;
  if (t >= 1.0f) return b;
  uint8_t ar = (a >> 16) & 0xFF, ag = (a >> 8) & 0xFF, ab = a & 0xFF;
  uint8_t br = (b >> 16) & 0xFF, bg = (b >> 8) & 0xFF, bb = b & 0xFF;
  uint8_t r = (uint8_t)(ar + (br - ar) * t);
  uint8_t g = (uint8_t)(ag + (bg - ag) * t);
  uint8_t bl = (uint8_t)(ab + (bb - ab) * t);
  return ((uint32_t)r << 16) | ((uint32_t)g << 8) | bl;
}

static uint32_t speedColor(float tok_s) {
  if (tok_s < 80.0f)  return blendRgb888(COL_CYAN, COL_EMERALD, tok_s / 80.0f);
  if (tok_s < 180.0f) return blendRgb888(COL_EMERALD, COL_AMBER, (tok_s - 80.0f) / 100.0f);
  if (tok_s < 320.0f) return blendRgb888(COL_AMBER, COL_CORAL, (tok_s - 180.0f) / 140.0f);
  return COL_CORAL;
}

static uint32_t loadColor(uint8_t pct, uint32_t base_col) {
  if (pct >= 85) return COL_CORAL;
  if (pct >= 65) return COL_AMBER;
  return base_col;
}

// Mechanical cash-register / odometer rolling full-integer counter (zero scientific notation!)
// Uses per-digit vertical clip scrolling: fast continuous wheel spin during surges,
// crisp mechanical detent "click" (咔嗒) snap as each decimal place settles!
static void drawOdometerInt(LGFX_Sprite& g, int cx, int cy, int box_w, int box_h,
                            double val, double vel, uint32_t bg_col,
                            bool draw_capsule, bool small_font, float glow_alpha) {
  if (val < 0.0) val = 0.0;
  int64_t floor_val = (int64_t)floor(val);

  // Determine number of digits (at least 1)
  int ndigits = 1;
  {
    int64_t tmp = floor_val;
    while (tmp >= 10 && ndigits < 14) {
      tmp /= 10;
      ndigits++;
    }
  }
  int ncommas = (ndigits - 1) / 3;

  // Auto-select font so even 11+ digit numbers never clip horizontally
  const FastFont* ff = small_font ? &g_ff_mono16 : &g_ff_mono20;
  int dig_w = fastTextWidth(*ff, "0");
  int com_w = max(5, (int)roundf(dig_w * 0.56f));
  int total_w = ndigits * dig_w + ncommas * com_w;
  if (!small_font && total_w > box_w - 10) {
    ff = &g_ff_mono16;
    dig_w = fastTextWidth(*ff, "0");
    com_w = max(4, (int)roundf(dig_w * 0.56f));
    total_w = ndigits * dig_w + ncommas * com_w;
    small_font = true;
  }

  int row_h = small_font ? 19 : 23;
  int bx = cx - box_w / 2;
  int by = cy - box_h / 2;

  if (draw_capsule) {
    uint32_t cap_bg = blendRgb888(bg_col, COL_GOLD, glow_alpha * 0.14f);
    uint32_t cap_bd = blendRgb888(COL_BORDER, COL_GOLD, 0.25f + glow_alpha * 0.75f);
    g.fillRoundRect(bx, by, box_w, box_h, 7, cap_bg);
    g.drawRoundRect(bx, by, box_w, box_h, 7, cap_bd);
    bg_col = cap_bg;
  }

  // Tight clip bounds for mechanical drum scroll (zero erase artifacts!)
  int cx0 = max(0, bx + 2);
  int cy0 = max(0, cy - row_h / 2);
  int cx1 = min(239, bx + box_w - 3);
  int cy1 = min(239, cy0 + row_h - 1);

  static const double POW10[15] = {
    1.0, 1e1, 1e2, 1e3, 1e4, 1e5, 1e6, 1e7, 1e8, 1e9, 1e10, 1e11, 1e12, 1e13, 1e14
  };

  int cur_x = cx - total_w / 2;
  char ch_cur[2]  = {0, 0};
  char ch_next[2] = {0, 0};

  for (int idx = 0; idx < ndigits; ++idx) {
    int p_idx = ndigits - 1 - idx;
    double p = POW10[p_idx];
    double scaled = val / p;
    double fl = floor(scaled);
    int d_cur  = (int)((int64_t)fl % 10);
    int d_next = (d_cur + 1) % 10;
    double sub = scaled - fl;

    double place_vel = fabs(vel) / p;
    float frac = 0.0f;
    bool spinning = false;
    if (place_vel >= 1.4) {
      frac = (float)sub;
      spinning = true;
    } else if (sub > 0.74) {
      float u = (float)((sub - 0.74) / 0.26);
      frac = u * u * (3.0f - 2.0f * u);
      spinning = (frac > 0.02f);
    }

    uint32_t dcol = COL_GOLD;
    if (spinning) {
      float hi = fminf(1.0f, 0.35f + (float)fmin(place_vel * 0.12, 0.65));
      dcol = blendRgb888(COL_GOLD, COL_TEXT_PRI, hi);
    } else if (glow_alpha > 0.01f) {
      dcol = blendRgb888(COL_GOLD, 0xFFF4CC, glow_alpha * 0.45f);
    }

    int d_cx = cur_x + dig_w / 2;
    ch_cur[0] = (char)('0' + d_cur);
    if (frac < 0.01f) {
      fastDrawText(g, *ff, ch_cur, d_cx, cy + 1, dcol, MC_DATUM, cx0, cy0, cx1, cy1);
    } else {
      int dy = (int)roundf(frac * (float)row_h);
      ch_next[0] = (char)('0' + d_next);
      fastDrawText(g, *ff, ch_cur,  d_cx, cy + 1 - dy,         dcol, MC_DATUM, cx0, cy0, cx1, cy1);
      fastDrawText(g, *ff, ch_next, d_cx, cy + 1 + row_h - dy, dcol, MC_DATUM, cx0, cy0, cx1, cy1);
    }
    cur_x += dig_w;

    if (p_idx > 0 && (p_idx % 3 == 0)) {
      uint32_t ccol = blendRgb888(bg_col, COL_GOLD, 0.48f);
      fastDrawText(g, *ff, ",", cur_x + com_w / 2, cy + 2, ccol, MC_DATUM, cx0, cy0, cx1, cy1);
      cur_x += com_w;
    }
  }

  if (draw_capsule) {
    uint32_t shade = blendRgb888(bg_col, 0x000000, 0.55f);
    g.drawFastHLine(bx + 5, by + 1, box_w - 10, shade);
    g.drawFastHLine(bx + 5, by + box_h - 2, box_w - 10, shade);
  }
}

// Start a smooth cash-register deposit roll to a new authoritative total
static void triggerTokenRoll(int64_t new_total, int64_t prev_auth_total, uint32_t now_ms) {
  if (new_total < 0) new_total = 0;
  if (prev_auth_total <= 0 && g_disp_tot <= 0.5) {
    // First boot sync: snap cleanly without fake counting from 0
    g_disp_tot = (double)new_total;
    g_roll_from_tot = (double)new_total;
    g_roll_to_tot = (double)new_total;
    g_roll_dur_ms = 0;
    return;
  }
  if (new_total < prev_auth_total) {
    // Midnight rollover (authoritative SQLite decreased): snap cleanly to new day's count
    g_disp_tot = (double)new_total;
    g_roll_from_tot = (double)new_total;
    g_roll_to_tot = (double)new_total;
    g_roll_dur_ms = 0;
    return;
  }
  double delta = (double)new_total - g_disp_tot;
  if (delta <= 0.5) {
    // Never visibly roll backwards if live estimator was a few tokens ahead within the same day
    return;
  }
  g_roll_from_tot = g_disp_tot;
  g_roll_to_tot = (double)new_total;
  g_roll_start_ms = now_ms;
  // Adaptive cash-register duration: crisp 0.75s for small ticks, up to 2.0s for huge surges
  if (delta < 500.0)        g_roll_dur_ms = 750;
  else if (delta < 10000.0) g_roll_dur_ms = 1150;
  else if (delta < 100000.0)g_roll_dur_ms = 1550;
  else                      g_roll_dur_ms = 1950;
  g_surge_glow_ms = now_ms;
}

static float currentSurgeGlow(uint32_t now_ms) {
  if (g_surge_glow_ms == 0) return 0.0f;
  uint32_t dt = now_ms - g_surge_glow_ms;
  if (dt >= 2100u) return 0.0f;
  float u = (float)dt / 2100.0f;
  return (1.0f - u) * (1.0f - u);
}

static void formatIntCommas(int64_t val, char* out, size_t out_sz) {
  if (val < 0) val = 0;
  char raw[24];
  snprintf(raw, sizeof(raw), "%lld", (long long)val);
  size_t len = strlen(raw);
  size_t commas = (len > 3) ? (len - 1) / 3 : 0;
  size_t total = len + commas;
  if (total + 1 > out_sz) {
    snprintf(out, out_sz, "%lld", (long long)val);
    return;
  }
  out[total] = '\0';
  size_t r = len;
  size_t w = total;
  size_t grp = 0;
  while (r > 0) {
    if (grp == 3) {
      out[--w] = ',';
      grp = 0;
    }
    out[--w] = raw[--r];
    grp++;
  }
}

static bool getLocalDateTime(struct tm* out_tm, uint32_t* out_ms_in_sec = nullptr) {
  if (!g_st.has_time) return false;
  uint32_t elapsed_ms = millis() - g_st.sync_ms;
  int64_t local_sec = g_st.sync_utc_sec + (int64_t)g_st.tz_offset_sec + (int64_t)(elapsed_ms / 1000u);
  if (out_ms_in_sec) *out_ms_in_sec = elapsed_ms % 1000u;
  time_t t = (time_t)local_sec;
  gmtime_r(&t, out_tm);
  return true;
}

// =============================================================================
// Direct RGB565 Framebuffer VLW Blitter (15x faster than virtual writeFillRect!)
// =============================================================================
static inline uint32_t readBe32(const uint8_t* p) {
  return ((uint32_t)p[0] << 24) | ((uint32_t)p[1] << 16) | ((uint32_t)p[2] << 8) | (uint32_t)p[3];
}

static inline uint16_t packFb565(uint8_t r, uint8_t g, uint8_t b) {
  uint16_t v = (uint16_t)(((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3));
  return g_fb_swapped ? (uint16_t)((v >> 8) | (v << 8)) : v;
}

static inline uint16_t unpackFb565(uint16_t raw) {
  return g_fb_swapped ? (uint16_t)((raw >> 8) | (raw << 8)) : raw;
}

static inline uint16_t decodeUtf8Next(const char*& p) {
  uint8_t c = (uint8_t)*p++;
  if (c < 0x80) return c;
  if ((c & 0xE0) == 0xC0 && p[0]) {
    uint16_t r = ((uint16_t)(c & 0x1F) << 6) | ((uint8_t)*p++ & 0x3F);
    return r;
  }
  if ((c & 0xF0) == 0xE0 && p[0] && p[1]) {
    uint16_t r = ((uint16_t)(c & 0x0F) << 12) | ((uint16_t)((uint8_t)p[0] & 0x3F) << 6) | ((uint8_t)p[1] & 0x3F);
    p += 2;
    return r;
  }
  return '?';
}

static int fastTextWidth(const FastFont& ff, const char* s) {
  const lgfx::VLWfont* f = ff.vlw;
  int w = 0;
  const char* p = s;
  while (*p) {
    uint16_t cp = decodeUtf8Next(p);
    if (cp == 0x20) {
      uint16_t gNum = 0;
      if (f->getUnicodeIndex(cp, &gNum)) w += f->gxAdvance[gNum];
      else w += f->spaceWidth;
    } else {
      uint16_t gNum = 0;
      if (f->getUnicodeIndex(cp, &gNum)) w += f->gxAdvance[gNum];
      else w += f->spaceWidth;
    }
  }
  return w;
}

// Fast alpha-blended UTF-8 text rendering straight into 16-bit LGFX_Sprite RAM!
// datum: MC_DATUM, ML_DATUM, MR_DATUM
static void fastDrawText(LGFX_Sprite& spr_ref, const FastFont& ff, const char* s,
                         int cx, int cy, uint32_t fg_rgb888, uint8_t datum,
                         int clip_x0, int clip_y0, int clip_x1, int clip_y1) {
  if (!s || !s[0]) return;
  uint16_t* fb = (uint16_t*)spr_ref.getBuffer();
  if (!fb) return;

  // Hard bounds clamp: guarantee zero out-of-bounds sprite framebuffer writes
  if (clip_x0 < 0) clip_x0 = 0;
  if (clip_y0 < 0) clip_y0 = 0;
  if (clip_x1 > 239) clip_x1 = 239;
  if (clip_y1 > 239) clip_y1 = 239;
  if (clip_x0 > clip_x1 || clip_y0 > clip_y1) return;

  const lgfx::VLWfont* f = ff.vlw;
  int tw = fastTextWidth(ff, s);
  int x = cx;
  if (datum == MC_DATUM || datum == TC_DATUM || datum == BC_DATUM) x -= tw / 2;
  else if (datum == MR_DATUM || datum == TR_DATUM || datum == BR_DATUM) x -= tw;

  int y = cy;
  if (datum == MC_DATUM || datum == ML_DATUM || datum == MR_DATUM) y -= (int)f->yAdvance / 2;
  else if (datum == BC_DATUM || datum == BL_DATUM || datum == BR_DATUM) y -= (int)f->yAdvance;

  const uint8_t fr = (fg_rgb888 >> 16) & 0xFF;
  const uint8_t fg = (fg_rgb888 >> 8) & 0xFF;
  const uint8_t fb_b = fg_rgb888 & 0xFF;
  const uint16_t fg_raw = packFb565(fr, fg, fb_b);

  const char* p = s;
  while (*p) {
    uint16_t cp = decodeUtf8Next(p);
    uint16_t gNum = 0;
    if (cp == 0x20) {
      if (f->getUnicodeIndex(cp, &gNum)) x += f->gxAdvance[gNum];
      else x += f->spaceWidth;
      continue;
    }
    if (!f->getUnicodeIndex(cp, &gNum)) {
      x += f->spaceWidth;
      continue;
    }
    const uint8_t* rec = ff.raw + 24u + (uint32_t)gNum * 28u;
    int gh   = (int)readBe32(rec + 4);
    int gw   = (int)readBe32(rec + 8);
    int xAdv = (int)readBe32(rec + 12);
    int dY   = (int)(int16_t)readBe32(rec + 16);
    int dX   = (int)(int8_t)readBe32(rec + 20);

    int gx0 = x + dX;
    int gy0 = y + (int)f->maxAscent - dY;

    if (gw > 0 && gh > 0) {
      int rx0 = (gx0 < clip_x0) ? (clip_x0 - gx0) : 0;
      int ry0 = (gy0 < clip_y0) ? (clip_y0 - gy0) : 0;
      int rx1 = (gx0 + gw - 1 > clip_x1) ? (clip_x1 - gx0 + 1) : gw;
      int ry1 = (gy0 + gh - 1 > clip_y1) ? (clip_y1 - gy0 + 1) : gh;

      if (rx0 < rx1 && ry0 < ry1) {
        const uint8_t* bmp = ff.raw + f->gBitmap[gNum];
        for (int row = ry0; row < ry1; ++row) {
          const uint8_t* src_row = bmp + row * gw;
          uint16_t* dst_row = fb + (gy0 + row) * 240 + gx0;
          for (int col = rx0; col < rx1; ++col) {
            uint8_t a = src_row[col];
            if (a == 0) continue;
            if (a == 255) {
              dst_row[col] = fg_raw;
            } else {
              uint16_t bg16 = unpackFb565(dst_row[col]);
              uint8_t br = (uint8_t)((bg16 >> 8) & 0xF8);
              uint8_t bg = (uint8_t)((bg16 >> 3) & 0xFC);
              uint8_t bb = (uint8_t)((bg16 << 3) & 0xF8);
              uint32_t alpha = (uint32_t)a + 1u;
              uint32_t inv   = 257u - alpha;
              uint8_t nr = (uint8_t)((fr * alpha + br * inv) >> 8);
              uint8_t ng = (uint8_t)((fg * alpha + bg * inv) >> 8);
              uint8_t nb = (uint8_t)((fb_b * alpha + bb * inv) >> 8);
              dst_row[col] = packFb565(nr, ng, nb);
            }
          }
        }
      }
    }
    x += xAdv;
  }
}

// =============================================================================
// Hardware Init & Persistence
// =============================================================================
static void applyBacklightHardware(uint8_t level) {
  if (level == g_applied_br) return;
  g_applied_br = level;
  uint8_t duty = g_cfg.bl_invert ? (uint8_t)(255 - level) : level;
#if defined(ESP_ARDUINO_VERSION_MAJOR) && ESP_ARDUINO_VERSION_MAJOR >= 3
  ledcWrite(PIN_BL, duty);
#else
  ledcWrite(0, duty);
#endif
}

static void initBacklightPWM() {
#if defined(ESP_ARDUINO_VERSION_MAJOR) && ESP_ARDUINO_VERSION_MAJOR >= 3
  ledcAttach(PIN_BL, 5000, 8);
#else
  ledcSetup(0, 5000, 8);
  ledcAttachPin(PIN_BL, 0);
#endif
  g_applied_br = 255;
  applyBacklightHardware((uint8_t)g_cur_br);
}

static void loadConfig() {
  prefs.begin("glancediy", true);
  g_cfg.dc        = prefs.getUChar("dc", 2);
  g_cfg.rst       = prefs.getUChar("rst", 6);
  g_cfg.rotation  = prefs.getUChar("rot", 0);
  g_cfg.invert    = prefs.getUChar("inv", 1);
  g_cfg.rgb_order = prefs.getUChar("rgb", 0);
  g_cfg.bl_invert = prefs.getUChar("bl_inv", 0);
  prefs.end();
}

static void saveConfig() {
  prefs.begin("glancediy", false);
  prefs.putUChar("dc", g_cfg.dc);
  prefs.putUChar("rst", g_cfg.rst);
  prefs.putUChar("rot", g_cfg.rotation);
  prefs.putUChar("inv", g_cfg.invert);
  prefs.putUChar("rgb", g_cfg.rgb_order);
  prefs.putUChar("bl_inv", g_cfg.bl_invert);
  prefs.end();
}

static void initFonts() {
  g_f_num52.loadFont(&g_wrap_num52);
  g_f_mono20.loadFont(&g_wrap_mono20);
  g_f_mono16.loadFont(&g_wrap_mono16);
  g_f_cjk18.loadFont(&g_wrap_cjk18);
  g_f_cjk30.loadFont(&g_wrap_cjk30);
}

static void reinitDisplay() {
  if (spr) {
    spr->deleteSprite();
    delete spr;
    spr = nullptr;
  }
  if (lcd) {
    delete lcd;
    lcd = nullptr;
  }
  pinMode(2, OUTPUT);
  pinMode(6, OUTPUT);
  digitalWrite(2, HIGH);
  digitalWrite(6, HIGH);
  delay(20);

  lcd = new LGFX_GlanceC3();
  lcd->configure(g_cfg);

  spr = new LGFX_Sprite(lcd);
  spr->setColorDepth(16);
  g_sprite_full = (spr->createSprite(240, 240) != nullptr);
  if (g_sprite_full) {
    spr->setTextWrap(false);
    // Auto-detect native vs byte-swapped RGB565 layout in LGFX_Sprite buffer
    spr->drawPixel(0, 0, (uint32_t)0xFF0000);
    uint16_t sample = ((uint16_t*)spr->getBuffer())[0];
    g_fb_swapped = (sample == 0x00F8);
    spr->fillScreen(COL_BG);
  }
  g_applied_br = 255;
  applyBacklightHardware((uint8_t)g_cur_br);
}

// =============================================================================
// Drawing Primitives (35+ FPS Smooth Vector Engine)
// =============================================================================

// Draw a 24-LED open-bottom Chrono tachometer arc using precomputed integer quads (zero soft-float fillArc!)
static void drawChronoArc(LGFX_Sprite& g, float fill_frac, uint32_t active_col,
                          bool comet_mode, float comet_phase, bool breathe_idle, float t_sec) {
  static constexpr int NUM_LEDS = 24;
  uint32_t t0 = micros();
  for (int i = 0; i < NUM_LEDS; ++i) {
    uint32_t col = COL_TRACK;

    if (comet_mode) {
      float pos = fmodf(comet_phase * (float)NUM_LEDS, (float)NUM_LEDS);
      float d = pos - (float)i;
      if (d < 0.0f) d += (float)NUM_LEDS;
      if (d < 5.5f) {
        float inten = 1.0f - (d / 5.5f);
        inten = inten * inten;
        col = blendRgb888(COL_TRACK, active_col, 0.2f + 0.8f * inten);
      }
    } else if (breathe_idle) {
      float w = 0.5f + 0.5f * sinf(t_sec * 1.6f - i * 0.25f);
      col = blendRgb888(COL_TRACK, 0x294466, 0.35f + 0.45f * w);
    } else {
      float led_f = (float)(i + 1) / (float)NUM_LEDS;
      float prev_f = (float)i / (float)NUM_LEDS;
      if (fill_frac >= led_f) {
        float frac_along = (float)i / (float)(NUM_LEDS - 1);
        uint32_t seg_col = (active_col == 0) ? speedColor(frac_along * 340.0f) : active_col;
        float dist_head = fabsf(fill_frac * NUM_LEDS - (float)(i + 0.5f));
        if (dist_head < 1.5f) {
          float pulse = 0.25f + 0.25f * sinf(t_sec * 8.0f);
          seg_col = blendRgb888(seg_col, 0xFFFFFF, pulse * (1.0f - dist_head / 1.5f));
        }
        col = seg_col;
      } else if (fill_frac > prev_f) {
        float partial = (fill_frac - prev_f) * (float)NUM_LEDS;
        float frac_along = (float)i / (float)(NUM_LEDS - 1);
        uint32_t seg_col = (active_col == 0) ? speedColor(frac_along * 340.0f) : active_col;
        col = blendRgb888(COL_TRACK, seg_col, partial);
      }
    }
    drawLedQuad(g, g_chrono_leds[i], col);
  }
  g_prof_arc_us = micros() - t0;
}

// Draw full 360-deg 28-LED ring using precomputed integer quads
static void drawFullRing(LGFX_Sprite& g, float fill_frac, uint32_t col_main,
                         bool comet_mode, float head_deg, float trail_deg, float pulse_alpha) {
  static constexpr int NUM_LEDS = 28;
  uint32_t t0 = micros();
  for (int i = 0; i < NUM_LEDS; ++i) {
    float mid = g_full_leds[i].mid_deg;
    uint32_t col = COL_TRACK;

    if (comet_mode) {
      float d = fmodf(head_deg - mid + 720.0f, 360.0f);
      if (d < trail_deg) {
        float inten = 1.0f - (d / trail_deg);
        inten = inten * inten;
        col = blendRgb888(COL_TRACK, col_main, inten * pulse_alpha);
      } else {
        col = blendRgb888(COL_TRACK, col_main, 0.08f * pulse_alpha);
      }
    } else {
      float led_f = (float)(i + 1) / (float)NUM_LEDS;
      if (fill_frac >= led_f) {
        col = blendRgb888(COL_TRACK, col_main, pulse_alpha);
      } else if (fill_frac > (float)i / (float)NUM_LEDS) {
        float part = (fill_frac - (float)i / (float)NUM_LEDS) * (float)NUM_LEDS;
        col = blendRgb888(COL_TRACK, col_main, part * pulse_alpha);
      }
    }
    drawLedQuad(g, g_full_leds[i], col);
  }
  g_prof_arc_us = micros() - t0;
}

// Smooth area + line sparkline chart
static void drawSparkline(LGFX_Sprite& g, int x, int y, int w, int h,
                          const uint8_t* vals, uint8_t count,
                          uint32_t line_col, uint32_t fill_col,
                          bool draw_tip, float t_sec) {
  if (count < 2) {
    g.drawFastHLine(x, y + h - 2, w, blendRgb888(COL_BG, line_col, 0.25f));
    return;
  }
  int prev_px = x;
  int prev_py = y + h - 1 - (int)((vals[0] / 100.0f) * (h - 4));
  for (int i = 1; i < count; ++i) {
    int px = x + (int)((float)i * (w - 1) / (float)(count - 1));
    int py = y + h - 1 - (int)((vals[i] / 100.0f) * (h - 4));
    // Vertical tinted fill columns between prev_px..px
    if (fill_col != 0) {
      int dx = px - prev_px;
      if (dx <= 0) dx = 1;
      for (int sx = prev_px; sx <= px; ++sx) {
        float u = (float)(sx - prev_px) / (float)dx;
        int sy = (int)(prev_py + (py - prev_py) * u);
        if (sy < y + h - 1) {
          g.drawFastVLine(sx, sy + 1, (y + h - 1) - sy, fill_col);
        }
      }
    }
    g.drawLine(prev_px, prev_py, px, py, line_col);
    g.drawLine(prev_px, prev_py + 1, px, py + 1, blendRgb888(COL_BG, line_col, 0.6f));
    prev_px = px;
    prev_py = py;
  }
  if (draw_tip) {
    int r = (sinf(t_sec * 6.0f) > 0.0f) ? 3 : 2;
    g.fillCircle(prev_px, prev_py, r + 2, blendRgb888(COL_BG, line_col, 0.35f));
    g.fillCircle(prev_px, prev_py, r, COL_TEXT_PRI);
  }
}

static void drawBatteryIcon(LGFX_Sprite& g, int x, int y, int8_t pct, bool chg) {
  if (pct < 0) return;
  uint32_t col = (pct <= 15) ? COL_CORAL : (chg ? COL_EMERALD : COL_TEXT_SEC);
  g.drawRoundRect(x, y, 22, 12, 2, col);
  g.fillRect(x + 22, y + 3, 2, 6, col);
  int fw = (int)((18 * constrain((int)pct, 0, 100)) / 100);
  if (fw > 0) {
    g.fillRect(x + 2, y + 2, fw, 8, col);
  }
  if (chg) {
    // Tiny crisp bolt
    g.drawLine(x + 11, y + 1, x + 8, y + 6, COL_BG);
    g.drawLine(x + 8, y + 6, x + 13, y + 6, COL_BG);
    g.drawLine(x + 13, y + 6, x + 10, y + 10, COL_BG);
  }
}

// Charming 35 FPS animated mini hourglass for dock-unplugged standalone clock
static void drawMiniHourglass(LGFX_Sprite& g, int cx, int cy, float t_sec) {
  static constexpr int W = 13;  // half-width
  static constexpr int H = 17;  // half-height
  float cycle = fmodf(t_sec, 12.0f) / 12.0f;  // 0..1 smooth sand drain

  // Top & bottom glass caps
  g.fillRoundRect(cx - W - 2, cy - H - 2, (W + 2) * 2, 3, 1, COL_TEXT_SEC);
  g.fillRoundRect(cx - W - 2, cy + H, (W + 2) * 2, 3, 1, COL_TEXT_SEC);

  // Glass outline (X-frame)
  g.drawLine(cx - W, cy - H + 1, cx - 2, cy, COL_BORDER);
  g.drawLine(cx + W, cy - H + 1, cx + 2, cy, COL_BORDER);
  g.drawLine(cx - 2, cy, cx - W, cy + H - 1, COL_BORDER);
  g.drawLine(cx + 2, cy, cx + W, cy + H - 1, COL_BORDER);

  // Top remaining sand triangle
  float top_lvl = 1.0f - cycle;
  int top_h = (int)(top_lvl * (H - 3));
  if (top_h > 1) {
    int top_w = (int)((float)top_h / (float)(H - 2) * (W - 2));
    g.fillTriangle(cx - top_w, cy - 2 - top_h, cx + top_w, cy - 2 - top_h, cx, cy - 1, COL_GOLD);
  }

  // Bottom accumulated sand pile
  int bot_h = (int)(cycle * (H - 3));
  if (bot_h > 1) {
    int bot_w = (int)((0.35f + 0.65f * cycle) * (W - 2));
    g.fillTriangle(cx, cy + H - 1 - bot_h, cx - bot_w, cy + H - 1, cx + bot_w, cy + H - 1, COL_AMBER);
  }

  // Falling sand stream with sparkling moving grain dots
  if (cycle < 0.96f) {
    g.drawFastVLine(cx, cy, H - 1 - bot_h, blendRgb888(COL_BG, COL_GOLD, 0.55f));
    int grain_y = cy + 1 + ((int)(t_sec * 24.0f) % max(2, H - 2 - bot_h));
    g.fillCircle(cx, grain_y, 1, COL_TEXT_PRI);
  }
}

static uint32_t agentStateColor(const char* st) {
  if (strcmp(st, "work") == 0)  return COL_EMERALD;
  if (strcmp(st, "tools") == 0) return COL_VIOLET;
  if (strcmp(st, "wait") == 0)  return COL_AMBER;
  if (strcmp(st, "quest") == 0) return COL_PINK;
  if (strcmp(st, "err") == 0)   return COL_CORAL;
  if (strcmp(st, "done") == 0)  return COL_CYAN;
  return COL_TEXT_DIM;
}

// =============================================================================
// Screen 1: High-Density Chrono Cockpit (Active)
// =============================================================================
static void renderCockpit(LGFX_Sprite& g, float t_sec) {
  g_cur_screen = "cockpit";
  g.fillScreen(COL_BG);

  bool zj_working = (strcmp(g_st.zj_state, "work") == 0);
  bool zj_eject   = (strcmp(g_st.zj_state, "eject") == 0);
  bool is_tools   = (strcmp(g_st.phase, "tools") == 0 && g_disp_tok < 1.5f);
  bool is_gen     = (strcmp(g_st.phase, "gen") == 0 || g_disp_tok >= 1.0f);
  bool agents_busy = is_gen || is_tools;
  for (uint8_t i = 0; i < g_st.agent_count; ++i) {
    if (strcmp(g_st.agents[i].state, "work") == 0 || strcmp(g_st.agents[i].state, "tools") == 0) {
      agents_busy = true;
    }
  }
  bool zj_hero = (!agents_busy && zj_working);

  // 1. Outer 24-LED Chrono Tachometer Arc
  if (zj_hero) {
    drawChronoArc(g, g_disp_zj_pct / 100.0f, COL_CYAN, false, 0.0f, false, t_sec);
  } else if (is_tools) {
    drawChronoArc(g, 0.0f, COL_VIOLET, true, t_sec * 0.55f, false, t_sec);
  } else if (is_gen) {
    // Non-linear perceptual speed curve so 30 tok/s and 400 tok/s both feel lively
    float norm = sqrtf(fminf(g_disp_tok, 420.0f) / 420.0f);
    drawChronoArc(g, fmaxf(0.06f, norm), 0, false, 0.0f, false, t_sec);
  } else {
    drawChronoArc(g, 0.0f, COL_CYAN, false, 0.0f, true, t_sec);
  }

  // 2. Top Inner Band (y=36..54): Active Coding Agents (up to 2) or ZhiJi header
  if (zj_hero) {
    float p = 0.6f + 0.4f * sinf(t_sec * 5.0f);
    g.fillCircle(72, 42, 4, blendRgb888(COL_BG, COL_CYAN, p));
    fastDrawText(g, g_ff_cjk18, "知迹处理中", 82, 42, COL_CYAN, ML_DATUM);
  } else if (g_st.agent_count >= 2) {
    int w0 = fastTextWidth(g_ff_mono16, g_st.agents[0].name);
    int w1 = fastTextWidth(g_ff_mono16, g_st.agents[1].name);
    int total_w = 10 + w0 + 14 + 10 + w1;
    int sx = 120 - total_w / 2;
    for (int i = 0; i < 2; ++i) {
      uint32_t dc = agentStateColor(g_st.agents[i].state);
      float pulse = (strcmp(g_st.agents[i].state, "work") == 0 || strcmp(g_st.agents[i].state, "tools") == 0)
                        ? (0.55f + 0.45f * sinf(t_sec * 6.0f + i * 1.5f))
                        : 0.9f;
      g.fillCircle(sx + 4, 42, 4, blendRgb888(COL_BG, dc, pulse));
      fastDrawText(g, g_ff_mono16, g_st.agents[i].name, sx + 11, 43, COL_TEXT_PRI, ML_DATUM);
      sx += 10 + (i == 0 ? w0 : w1) + 14;
    }
  } else if (g_st.agent_count == 1) {
    uint32_t dc = agentStateColor(g_st.agents[0].state);
    float pulse = 0.55f + 0.45f * sinf(t_sec * 5.5f);
    int w0 = fastTextWidth(g_ff_mono20, g_st.agents[0].name);
    int sx = 120 - (12 + w0) / 2;
    g.fillCircle(sx + 4, 41, 4, blendRgb888(COL_BG, dc, pulse));
    fastDrawText(g, g_ff_mono20, g_st.agents[0].name, sx + 12, 42, COL_TEXT_PRI, ML_DATUM);
  } else {
    fastDrawText(g, g_ff_cjk18, "Agent 就绪", 120, 42, COL_TEXT_DIM, MC_DATUM);
  }

  // 3. Hero Center (y=54..104): Huge 52px tok/s (or ZhiJi %)
  if (zj_hero) {
    char pct_buf[12];
    snprintf(pct_buf, sizeof(pct_buf), "%u%%", (unsigned)roundf(g_disp_zj_pct));
    fastDrawText(g, g_ff_num52, pct_buf, 120, 81, COL_CYAN, MC_DATUM);
  } else {
    char spd_buf[12];
    if (is_tools) {
      fastDrawText(g, g_ff_cjk30, "工具中", 120, 80, COL_VIOLET, MC_DATUM);
    } else {
      int disp_i = (int)roundf(g_disp_tok);
      snprintf(spd_buf, sizeof(spd_buf), "%d", disp_i);
      uint32_t num_col = (disp_i > 0) ? speedColor(g_disp_tok) : COL_TEXT_PRI;
      int nw = fastTextWidth(g_ff_num52, spd_buf);
      int unit_w = 34;
      int base_x = 120 - unit_w / 2;
      if (nw > 105) base_x = 120;
      fastDrawText(g, g_ff_num52, spd_buf, base_x, 81, num_col, MC_DATUM);
      fastDrawText(g, g_ff_mono16, "t/s", base_x + nw / 2 + 4, 90, COL_TEXT_DIM, ML_DATUM);
    }
  }

  // 4. Equator Row (y=108..136): FULL UN-ABBREVIATED ROLLING CASH-REGISTER ODOMETER!
  {
    uint32_t t0 = micros();
    float glow = currentSurgeGlow(millis());
    drawOdometerInt(g, 120, 123, 196, 28, g_disp_tot, g_tot_vel, COL_CARD, true, false, glow);
    g_prof_odo_us = micros() - t0;
  }

  // 5. Split Telemetry Row (y=140..178): Left 60s Sparkline | Right Peak & Cost
  {
    // Left sparkline box
    uint32_t sp_col = is_tools ? COL_VIOLET : (is_gen ? speedColor(g_disp_tok) : COL_CYAN);
    uint32_t sp_fill = blendRgb888(COL_BG, sp_col, 0.22f);
    drawSparkline(g, 34, 143, 94, 34, g_st.speed_hist, g_st.speed_hist_n, sp_col, sp_fill, true, t_sec);

    // Subtle divider
    g.drawFastVLine(134, 144, 32, COL_BORDER);

    // Right stacked metrics: Peak + Cost
    char peak_buf[16];
    char cost_buf[16];
    snprintf(peak_buf, sizeof(peak_buf), "P %d", (int)g_st.peak_tok_s);
    snprintf(cost_buf, sizeof(cost_buf), "$%.2f", g_st.cost_usd);

    fastDrawText(g, g_ff_mono16, peak_buf, 141, 151, COL_AMBER, ML_DATUM);
    fastDrawText(g, g_ff_mono16, cost_buf, 141, 170, COL_EMERALD, ML_DATUM);
  }

  // 6. Smart Full-Width Bottom Dock (y=186..234, NO 151 backlog!)
  if (zj_working) {
    // Priority 1: ZhiJi actively importing/transcribing + 5 stage blocks
    g.fillRoundRect(8, 187, 224, 47, 10, COL_CARD_CYAN);
    g.drawRoundRect(8, 187, 224, 47, 10, blendRgb888(COL_BORDER, COL_CYAN, 0.55f));

    fastDrawText(g, g_ff_cjk18, g_st.zj_label[0] ? g_st.zj_label : "知迹转写中", 16, 201, COL_TEXT_PRI, ML_DATUM);

    char right_buf[20];
    if (g_st.zj_eta[0]) {
      snprintf(right_buf, sizeof(right_buf), "%u%% %s", (unsigned)g_st.zj_pct, g_st.zj_eta);
    } else {
      snprintf(right_buf, sizeof(right_buf), "%u%%", (unsigned)g_st.zj_pct);
    }
    fastDrawText(g, g_ff_mono16, right_buf, 224, 201, COL_CYAN, MR_DATUM);

    // 5 chunky stage blocks
    int seg_y = 217;
    int seg_w = 38;
    int seg_gap = 4;
    int seg_x0 = 17;
    for (int i = 0; i < 5; ++i) {
      char s = g_st.zj_segs[i];
      uint32_t sc = COL_TRACK;
      if (s == 'd') {
        sc = COL_EMERALD;
      } else if (s == 'r') {
        float pulse = 0.55f + 0.45f * sinf(t_sec * 6.5f);
        sc = blendRgb888(0x143348u, COL_CYAN, pulse);
      }
      g.fillRoundRect(seg_x0 + i * (seg_w + seg_gap), seg_y, seg_w, 10, 3, sc);
    }
  } else if (zj_eject) {
    float pulse = 0.55f + 0.45f * sinf(t_sec * 4.5f);
    uint32_t bcol = blendRgb888(0x164A32u, COL_EMERALD, pulse);
    g.fillRoundRect(8, 187, 224, 47, 10, COL_CARD_GREEN);
    g.drawRoundRect(8, 187, 224, 47, 10, bcol);
    g.fillTriangle(26, 203, 19, 213, 33, 213, COL_EMERALD);
    g.fillRect(19, 216, 15, 3, COL_EMERALD);

    fastDrawText(g, g_ff_cjk18, "可安全拔麦", 44, 211, COL_EMERALD, ML_DATUM);
    fastDrawText(g, g_ff_mono16, "DJI Mic", 222, 211, COL_TEXT_SEC, MR_DATUM);
  } else {
    g.fillRoundRect(8, 187, 224, 47, 10, COL_CARD);
    g.drawRoundRect(8, 187, 224, 47, 10, COL_BORDER);

    uint32_t cpu_col = loadColor(g_st.cpu_pct, COL_CYAN);
    uint32_t mem_col = loadColor(g_st.mem_pct, COL_VIOLET);

    char cbuf[12], mbuf[12];
    snprintf(cbuf, sizeof(cbuf), "CPU %2u%%", (unsigned)g_st.cpu_pct);
    snprintf(mbuf, sizeof(mbuf), "MEM %2u%%", (unsigned)g_st.mem_pct);

    fastDrawText(g, g_ff_mono16, cbuf, 16, 201, cpu_col, ML_DATUM);
    fastDrawText(g, g_ff_mono16, mbuf, 124, 201, mem_col, ML_DATUM);

    int bar_w = 96;
    g.fillRoundRect(16, 217, bar_w, 8, 3, COL_TRACK);
    int cw = (bar_w * constrain((int)g_st.cpu_pct, 0, 100)) / 100;
    if (cw > 2) g.fillRoundRect(16, 217, cw, 8, 3, cpu_col);

    g.fillRoundRect(124, 217, bar_w, 8, 3, COL_TRACK);
    int mw = (bar_w * constrain((int)g_st.mem_pct, 0, 100)) / 100;
    if (mw > 2) g.fillRoundRect(124, 217, mw, 8, 3, mem_col);
  }
}

// =============================================================================
// Screen 2: Original-Glance-Style System Standby (Docked & Idle)
// =============================================================================
static void renderSystemStandby(LGFX_Sprite& g, float t_sec) {
  g_cur_screen = "standby_sys";
  g.fillScreen(COL_BG);

  struct tm tmv;
  uint32_t ms_part = 0;
  bool has_t = getLocalDateTime(&tmv, &ms_part);

  // 1. Top Bar: Date + Weekday (left) | Battery (right)
  if (has_t) {
    char dbuf[24];
    snprintf(dbuf, sizeof(dbuf), "%02d/%02d %s", tmv.tm_mon + 1, tmv.tm_mday,
             WEEKDAYS_CN[tmv.tm_wday % 7]);
    fastDrawText(g, g_ff_cjk18, dbuf, 12, 17, COL_TEXT_SEC, ML_DATUM);
  }
  if (g_st.bat_pct >= 0) {
    char bbuf[10];
    snprintf(bbuf, sizeof(bbuf), "%d%%", (int)g_st.bat_pct);
    fastDrawText(g, g_ff_mono16, bbuf, 228, 17, g_st.bat_chg ? COL_EMERALD : COL_TEXT_SEC, MR_DATUM);
    int bw = fastTextWidth(g_ff_mono16, bbuf);
    drawBatteryIcon(g, 228 - bw - 30, 11, g_st.bat_pct, g_st.bat_chg);
  }

  // 2. Hero Clock (52px, balanced spacing around transparent pulsing colon)
  if (has_t) {
    char hbuf[4], mbuf[4];
    snprintf(hbuf, sizeof(hbuf), "%02d", tmv.tm_hour);
    snprintf(mbuf, sizeof(mbuf), "%02d", tmv.tm_min);
    fastDrawText(g, g_ff_num52, hbuf, 107, 58, COL_TEXT_PRI, MR_DATUM);
    fastDrawText(g, g_ff_num52, mbuf, 133, 58, COL_TEXT_PRI, ML_DATUM);

    float colon_a = 0.30f + 0.70f * (0.5f + 0.5f * cosf((float)ms_part / 1000.0f * 2.0f * (float)M_PI));
    fastDrawText(g, g_ff_num52, ":", 120, 56, blendRgb888(COL_BG, COL_CYAN, colon_a), MC_DATUM);

    // Smooth 35 FPS seconds progress bar
    float sec_frac = ((float)tmv.tm_sec + (float)ms_part / 1000.0f) / 60.0f;
    g.fillRoundRect(14, 88, 212, 4, 2, COL_TRACK);
    int sw = max(4, (int)(212.0f * sec_frac));
    g.fillRoundRect(14, 88, sw, 4, 2, blendRgb888(COL_CYAN, COL_EMERALD, sec_frac));
  }

  // 3. Original-Glance Dual Live CPU & MEM Waveform Card (y=98..166)
  g.fillRoundRect(10, 98, 220, 68, 10, COL_CARD);
  g.drawRoundRect(10, 98, 220, 68, 10, COL_BORDER);

  // Subtle horizontal gridlines
  g.drawFastHLine(16, 134, 208, COL_GRID);
  g.drawFastHLine(16, 150, 208, COL_GRID);

  uint32_t cpu_col = loadColor(g_st.cpu_pct, COL_CYAN);
  uint32_t mem_col = loadColor(g_st.mem_pct, COL_VIOLET);

  char cbuf[16], mbuf[16];
  snprintf(cbuf, sizeof(cbuf), "CPU %u%%", (unsigned)g_st.cpu_pct);
  snprintf(mbuf, sizeof(mbuf), "MEM %u%%", (unsigned)g_st.mem_pct);
  fastDrawText(g, g_ff_mono16, cbuf, 18, 111, cpu_col, ML_DATUM);
  fastDrawText(g, g_ff_mono16, mbuf, 222, 111, mem_col, MR_DATUM);

  // Plot MEM first (violet), then CPU on top (cyan)
  drawSparkline(g, 16, 122, 208, 40, g_st.mem_hist, g_st.mem_hist_n,
                mem_col, blendRgb888(COL_CARD, mem_col, 0.20f), false, t_sec);
  drawSparkline(g, 16, 122, 208, 40, g_st.cpu_hist, g_st.cpu_hist_n,
                cpu_col, blendRgb888(COL_CARD, cpu_col, 0.24f), true, t_sec);

  // 4. Bottom Card (y=172..234): Today's Full-Integer Token Counter (or Mic Eject!)
  bool zj_eject = (strcmp(g_st.zj_state, "eject") == 0);
  if (zj_eject) {
    float pulse = 0.55f + 0.45f * sinf(t_sec * 4.5f);
    g.fillRoundRect(10, 172, 220, 62, 10, COL_CARD_GREEN);
    g.drawRoundRect(10, 172, 220, 62, 10, blendRgb888(0x164A32u, COL_EMERALD, pulse));
    fastDrawText(g, g_ff_cjk18, "可安全拔麦 · DJI Mic", 120, 191, COL_EMERALD, MC_DATUM);

    float glow = currentSurgeGlow(millis());
    drawOdometerInt(g, 120, 217, 206, 24, g_disp_tot, g_tot_vel, COL_CARD_GREEN, false, false, glow);
  } else {
    g.fillRoundRect(10, 172, 220, 62, 10, COL_CARD);
    g.drawRoundRect(10, 172, 220, 62, 10, COL_BORDER);

    fastDrawText(g, g_ff_cjk18, "今日 Token", 18, 188, COL_TEXT_SEC, ML_DATUM);

    char meta[24];
    snprintf(meta, sizeof(meta), "$%.2f P%d", g_st.cost_usd, (int)g_st.peak_tok_s);
    fastDrawText(g, g_ff_mono16, meta, 222, 188, COL_EMERALD, MR_DATUM);

    float glow = currentSurgeGlow(millis());
    drawOdometerInt(g, 120, 217, 206, 24, g_disp_tot, g_tot_vel, COL_CARD, false, false, glow);
  }
}

// =============================================================================
// Screen 3: Dock-Unplugged Standalone Ambient Clock (MacBook away from dock)
// =============================================================================
static void renderUnpluggedStandby(LGFX_Sprite& g, float t_sec) {
  g_cur_screen = "standby_unplugged";
  g.fillScreen(COL_BG);

  struct tm tmv;
  uint32_t ms_part = 0;
  bool has_t = getLocalDateTime(&tmv, &ms_part);

  // Smooth 35 FPS 28-LED seconds sweep comet around the full bezel
  float sec_angle = has_t
      ? fmodf(270.0f + ((float)tmv.tm_sec + (float)ms_part / 1000.0f) * 6.0f, 360.0f)
      : fmodf(270.0f + t_sec * 48.0f, 360.0f);
  drawFullRing(g, 0.0f, COL_CYAN, true, sec_angle, 95.0f, 0.85f);

  if (has_t) {
    char dbuf[24];
    snprintf(dbuf, sizeof(dbuf), "%02d/%02d %s", tmv.tm_mon + 1, tmv.tm_mday,
             WEEKDAYS_CN[tmv.tm_wday % 7]);
    fastDrawText(g, g_ff_cjk18, dbuf, 120, 40, COL_TEXT_SEC, MC_DATUM);

    char hbuf[4], mbuf[4];
    snprintf(hbuf, sizeof(hbuf), "%02d", tmv.tm_hour);
    snprintf(mbuf, sizeof(mbuf), "%02d", tmv.tm_min);
    fastDrawText(g, g_ff_num52, hbuf, 107, 84, COL_TEXT_PRI, MR_DATUM);
    fastDrawText(g, g_ff_num52, mbuf, 133, 84, COL_TEXT_PRI, ML_DATUM);
    float ca = 0.30f + 0.70f * (0.5f + 0.5f * cosf((float)ms_part / 1000.0f * 2.0f * (float)M_PI));
    fastDrawText(g, g_ff_num52, ":", 120, 82, blendRgb888(COL_BG, COL_CYAN, ca), MC_DATUM);

    drawMiniHourglass(g, 48, 146, t_sec);
    fastDrawText(g, g_ff_cjk18, "今日 Token", 72, 134, COL_TEXT_DIM, ML_DATUM);

    char tok_str[28];
    formatIntCommas((int64_t)llround(g_disp_tot), tok_str, sizeof(tok_str));
    fastDrawText(g, g_ff_mono16, tok_str, 72, 156, COL_GOLD, ML_DATUM);

    g.fillRoundRect(74, 184, 92, 24, 12, COL_CARD);
    fastDrawText(g, g_ff_cjk18, "离坞待机", 120, 196, COL_TEXT_DIM, MC_DATUM);
  } else {
    drawMiniHourglass(g, 120, 96, t_sec);
    fastDrawText(g, g_ff_cjk18, "等待连接 Mac", 120, 154, COL_TEXT_SEC, MC_DATUM);
  }
}

// =============================================================================
// Screen 4: Triggered Celebrations & Alerts (35 FPS Native!)
// =============================================================================
static void renderTrigger(LGFX_Sprite& g, float t_sec) {
  g_cur_screen = "trigger";
  float elapsed = (float)(millis() - g_trig_start_ms) / 1000.0f;

  bool is_agent_done = (strcmp(g_st.trig_kind, "agent_done") == 0);
  bool is_zj_done    = (strcmp(g_st.trig_kind, "zhiji_done") == 0);
  bool is_mic_eject  = (strcmp(g_st.trig_kind, "mic_eject") == 0);
  bool is_wait       = (strcmp(g_st.trig_kind, "wait") == 0);
  bool is_quest      = (strcmp(g_st.trig_kind, "quest") == 0);
  bool is_alert      = (is_wait || is_quest ||
                        strcmp(g_st.trig_kind, "err") == 0 ||
                        strcmp(g_st.trig_kind, "blocked") == 0);

  uint32_t accent = COL_EMERALD;
  if (is_zj_done)   accent = COL_CYAN;
  if (is_mic_eject) accent = COL_EMERALD;
  if (is_wait)      accent = COL_AMBER;
  if (is_quest)     accent = COL_PINK;
  if (strcmp(g_st.trig_kind, "err") == 0 || strcmp(g_st.trig_kind, "blocked") == 0) accent = COL_CORAL;

  // Tinted dark background glow
  uint32_t bg = blendRgb888(COL_BG, accent, is_alert ? (0.08f + 0.05f * sinf(t_sec * 5.0f)) : 0.07f);
  g.fillScreen(bg);

  // Expanding smooth shockwave rings during first 2.0s of a new trigger!
  if (elapsed < 2.2f) {
    for (int w = 0; w < 2; ++w) {
      float wt = elapsed - w * 0.45f;
      if (wt > 0.0f && wt < 1.3f) {
        float u = wt / 1.3f;
        float rad = 22.0f + u * 96.0f;
        float alpha = (1.0f - u) * (1.0f - u) * 0.85f;
        uint32_t rc = blendRgb888(bg, accent, alpha);
        g.drawCircle(120, 120, (int)rad, rc);
        g.drawCircle(120, 120, (int)rad - 1, rc);
      }
    }
  }

  // Outer 28-LED ring
  if (is_alert) {
    float head = fmodf(t_sec * 240.0f, 360.0f);
    float pulse = 0.65f + 0.35f * sinf(t_sec * 6.5f);
    drawFullRing(g, 0.0f, accent, true, head, 130.0f, pulse);
  } else if (elapsed < 0.9f) {
    // Fast clockwise celebration sweep on entry
    float sweep = fminf(1.0f, elapsed / 0.75f);
    drawFullRing(g, sweep, accent, false, 0.0f, 0.0f, 1.0f);
  } else {
    // Smooth countdown ring matching remaining hold fraction
    float rem = (g_st.trig_pct > 0) ? ((float)g_st.trig_pct / 100.0f) : 1.0f;
    float breathe = 0.80f + 0.20f * sinf(t_sec * 4.0f);
    drawFullRing(g, rem, accent, false, 0.0f, 0.0f, breathe);
  }

  // Top Geometric Badge Icon (y=40..72)
  float pop = (elapsed < 0.25f) ? (0.6f + 0.4f * (elapsed / 0.25f)) : 1.0f;
  int r_ico = (int)(22.0f * pop);
  g.fillCircle(120, 56, r_ico, blendRgb888(bg, accent, 0.24f));
  g.drawCircle(120, 56, r_ico, accent);

  if (is_agent_done || is_zj_done) {
    // Bold checkmark (fast integer parallel lines)
    for (int d = -1; d <= 1; ++d) {
      g.drawLine(109, 56 + d, 117, 64 + d, accent);
      g.drawLine(117, 64 + d, 133, 47 + d, accent);
    }
  } else if (is_mic_eject) {
    g.fillTriangle(120, 44, 108, 59, 132, 59, accent);
    g.fillRoundRect(108, 63, 24, 5, 2, accent);
  } else if (is_quest) {
    fastDrawText(g, g_ff_cjk30, "?", 120, 56, accent, MC_DATUM);
  } else {
    g.fillRoundRect(118, 43, 5, 16, 2, accent);
    g.fillCircle(120, 65, 3, accent);
  }

  // Big 30px Chinese Headline (0.5m crystal clear!)
  fastDrawText(g, g_ff_cjk30, g_st.trig_title[0] ? g_st.trig_title : "已完成", 120, 108, COL_TEXT_PRI, MC_DATUM);

  // Subtitle (18px PingFang SC)
  if (g_st.trig_sub[0]) {
    fastDrawText(g, g_ff_cjk18, g_st.trig_sub, 120, 146, COL_TEXT_SEC, MC_DATUM);
  }

  // Bottom Pill: optional extra badge (e.g. "可拔麦"), OR rolling full-integer tokens on agent_done
  if (g_st.trig_badge[0]) {
    g.fillRoundRect(68, 170, 104, 28, 14, COL_CARD_GREEN);
    g.drawRoundRect(68, 170, 104, 28, 14, COL_EMERALD);
    fastDrawText(g, g_ff_cjk18, g_st.trig_badge, 120, 184, COL_EMERALD, MC_DATUM);
  } else if (is_agent_done && g_disp_tot > 0.5) {
    float glow = currentSurgeGlow(millis());
    drawOdometerInt(g, 120, 185, 176, 26, g_disp_tot, g_tot_vel, COL_CARD, true, true, glow);
  }
}

// =============================================================================
// Serial JSON Protocol & Text Calibration / Demo Commands
// =============================================================================
static void copyStr(char* dst, size_t dst_sz, const char* src) {
  if (!src) {
    dst[0] = '\0';
    return;
  }
  strncpy(dst, src, dst_sz - 1);
  dst[dst_sz - 1] = '\0';
}

static void parseJsonPacket(const char* json_str) {
  JsonDocument doc;
  DeserializationError err = deserializeJson(doc, json_str);
  if (err) {
    Serial.printf("ERR JSON %s\n", err.c_str());
    Serial.flush();
    return;
  }

  uint32_t now_ms = millis();
  g_last_pkt_ms = now_ms;
  g_host_online = true;

  if (doc["ts"].is<int64_t>()) {
    g_st.sync_utc_sec = doc["ts"].as<int64_t>();
    g_st.sync_ms = now_ms;
    g_st.has_time = true;
  }
  if (doc["tz"].is<int32_t>())  g_st.tz_offset_sec = doc["tz"].as<int32_t>();
  if (doc["br"].is<int>())      g_st.active_br  = (uint8_t)constrain(doc["br"].as<int>(), 10, 255);
  if (doc["sbr"].is<int>())     g_st.standby_br = (uint8_t)constrain(doc["sbr"].as<int>(), 8, 200);
  if (doc["idle"].is<uint32_t>()) g_st.idle_sec = doc["idle"].as<uint32_t>();

  if (doc["tok"].is<float>() || doc["tok"].is<int>()) g_st.tok_s = doc["tok"].as<float>();
  if (doc["peak"].is<int>())    g_st.peak_tok_s   = doc["peak"].as<int32_t>();
  if (doc["cost"].is<float>() || doc["cost"].is<int>()) g_st.cost_usd = doc["cost"].as<float>();
  if (doc["tot"].is<int64_t>()) {
    int64_t new_tot = doc["tot"].as<int64_t>();
    int64_t prev_tot = g_st.today_tokens;
    if (new_tot != prev_tot) {
      g_st.today_tokens = new_tot;
      triggerTokenRoll(new_tot, prev_tot, now_ms);
    }
  }
  if (doc["ph"].is<const char*>()) copyStr(g_st.phase, sizeof(g_st.phase), doc["ph"].as<const char*>());

  // Agents
  if (doc["ag"].is<JsonArray>()) {
    JsonArray arr = doc["ag"].as<JsonArray>();
    g_st.agent_count = 0;
    for (JsonVariant v : arr) {
      if (g_st.agent_count >= 2) break;
      copyStr(g_st.agents[g_st.agent_count].name, sizeof(g_st.agents[0].name), v["n"] | "");
      copyStr(g_st.agents[g_st.agent_count].state, sizeof(g_st.agents[0].state), v["s"] | "idle");
      g_st.agent_count++;
    }
  }

  // Histories
  if (doc["sh"].is<JsonArray>()) {
    JsonArray arr = doc["sh"].as<JsonArray>();
    uint8_t n = 0;
    for (JsonVariant v : arr) {
      if (n >= MAX_HIST) break;
      g_st.speed_hist[n++] = (uint8_t)constrain(v.as<int>(), 0, 100);
    }
    g_st.speed_hist_n = n;
  }
  if (doc["cpu"].is<int>()) g_st.cpu_pct = (uint8_t)constrain(doc["cpu"].as<int>(), 0, 100);
  if (doc["mem"].is<int>()) g_st.mem_pct = (uint8_t)constrain(doc["mem"].as<int>(), 0, 100);
  if (doc["ch"].is<JsonArray>()) {
    JsonArray arr = doc["ch"].as<JsonArray>();
    uint8_t n = 0;
    for (JsonVariant v : arr) {
      if (n >= MAX_HIST) break;
      g_st.cpu_hist[n++] = (uint8_t)constrain(v.as<int>(), 0, 100);
    }
    g_st.cpu_hist_n = n;
  }
  if (doc["mh"].is<JsonArray>()) {
    JsonArray arr = doc["mh"].as<JsonArray>();
    uint8_t n = 0;
    for (JsonVariant v : arr) {
      if (n >= MAX_HIST) break;
      g_st.mem_hist[n++] = (uint8_t)constrain(v.as<int>(), 0, 100);
    }
    g_st.mem_hist_n = n;
  }
  if (doc["bat"].is<int>()) g_st.bat_pct = (int8_t)constrain(doc["bat"].as<int>(), -1, 100);
  if (doc["chg"].is<int>()) g_st.bat_chg = (doc["chg"].as<int>() != 0);

  // ZhiJi
  if (doc["zj"].is<JsonObject>()) {
    JsonObject zj = doc["zj"].as<JsonObject>();
    copyStr(g_st.zj_state, sizeof(g_st.zj_state), zj["st"] | "idle");
    copyStr(g_st.zj_label, sizeof(g_st.zj_label), zj["lbl"] | "");
    g_st.zj_pct = (uint8_t)constrain(zj["pct"] | 0, 0, 100);
    copyStr(g_st.zj_eta, sizeof(g_st.zj_eta), zj["eta"] | "");
    copyStr(g_st.zj_segs, sizeof(g_st.zj_segs), zj["seg"] | "");
  }

  // Trigger
  if (doc["tr"].is<JsonObject>()) {
    JsonObject tr = doc["tr"].as<JsonObject>();
    uint32_t seq = tr["seq"] | 0u;
    copyStr(g_st.trig_kind, sizeof(g_st.trig_kind), tr["k"] | "");
    copyStr(g_st.trig_title, sizeof(g_st.trig_title), tr["t"] | "");
    copyStr(g_st.trig_sub, sizeof(g_st.trig_sub), tr["s"] | "");
    copyStr(g_st.trig_badge, sizeof(g_st.trig_badge), tr["b"] | "");
    g_st.trig_pct = (uint8_t)constrain(tr["p"] | 0, 0, 100);
    g_st.trig_alt = ((tr["alt"] | 0) != 0);
    g_st.trig_seq = seq;

    if (seq != 0 && seq != g_last_trig_seq && g_st.trig_kind[0] != '\0') {
      g_last_trig_seq = seq;
      g_trig_start_ms = now_ms;
      g_flash_start_ms = now_ms;
      g_flash_active = true;
    }
  } else {
    g_st.trig_kind[0] = '\0';
  }

  Serial.println("OK");
  Serial.flush();
}

static void handleBangCommand(const char* raw_cmd) {
  String cmd(raw_cmd);
  cmd.trim();
  if (cmd == "ping") {
    Serial.println("PONG");
    Serial.flush();
    return;
  }
  if (cmd == "p1") { g_cfg.dc = 2; g_cfg.rst = 6; reinitDisplay(); }
  else if (cmd == "p2") { g_cfg.dc = 6; g_cfg.rst = 2; reinitDisplay(); }
  else if (cmd.startsWith("r") && cmd.length() == 2) {
    g_cfg.rotation = (uint8_t)constrain(cmd[1] - '0', 0, 3);
    reinitDisplay();
  }
  else if (cmd == "i0") { g_cfg.invert = 0; reinitDisplay(); }
  else if (cmd == "i1") { g_cfg.invert = 1; reinitDisplay(); }
  else if (cmd == "o0") { g_cfg.rgb_order = 0; reinitDisplay(); }
  else if (cmd == "o1") { g_cfg.rgb_order = 1; reinitDisplay(); }
  else if (cmd == "n0") { g_cfg.bl_invert = 0; g_applied_br = 255; }
  else if (cmd == "n1") { g_cfg.bl_invert = 1; g_applied_br = 255; }
  else if (cmd.startsWith("b")) {
    g_st.active_br = (uint8_t)constrain(cmd.substring(1).toInt(), 0, 255);
  }
  else if (cmd.startsWith("demo ")) {
    String which = cmd.substring(5);
    which.trim();
    if (which == "live") {
      g_force_mode[0] = '\0';
      g_force_until_ms = 0;
    } else if (which == "deposit" || which == "coin") {
      // Simulate a juicy +184,329 token bank-deposit odometer roll right on live screen!
      int64_t base = (g_st.today_tokens > 0) ? g_st.today_tokens : 12345678LL;
      g_st.today_tokens = base + 184329LL;
      triggerTokenRoll(g_st.today_tokens, base, millis());
    } else {
      copyStr(g_force_mode, sizeof(g_force_mode), which.c_str());
      g_force_until_ms = millis() + 8000;
      g_trig_start_ms = millis();
      if (which == "agent_done" || which == "zhiji_done" || which == "mic_eject" || which == "wait") {
        g_flash_start_ms = millis();
        g_flash_active = true;
      }
    }
  }
  else if (cmd == "save") {
    saveConfig();
    Serial.println("SAVED");
    Serial.flush();
    return;
  }
  Serial.printf("OK fps=%.1f draw=%.1fms push=%.1fms arc=%.1fms odo=%.1fms heap=%lu spr=%s mode=%s bl=%u\n",
                g_measured_fps,
                g_prof_draw_us / 1000.0f, g_prof_push_us / 1000.0f,
                g_prof_arc_us / 1000.0f, g_prof_odo_us / 1000.0f,
                (unsigned long)ESP.getFreeHeap(),
                g_sprite_full ? "full" : "none", g_cur_screen, g_applied_br);
  Serial.flush();
}

static void pollSerialNonBlocking() {
  while (Serial.available() > 0) {
    int ch = Serial.read();
    if (ch < 0) break;
    if (ch == '\r') continue;
    if (ch == '\n') {
      g_line_buf[g_line_len] = '\0';
      if (g_line_len > 0) {
        if (g_line_buf[0] == 'J' && g_line_buf[1] == '{') {
          parseJsonPacket(g_line_buf + 1);
        } else if (g_line_buf[0] == '!') {
          handleBangCommand(g_line_buf + 1);
        } else if (strcmp(g_line_buf, "PING") == 0) {
          Serial.println("PONG");
          Serial.flush();
        }
      }
      g_line_len = 0;
    } else if (g_line_len < sizeof(g_line_buf) - 1) {
      g_line_buf[g_line_len++] = (char)ch;
    } else {
      // Overflow guard: reset line until next newline
      g_line_len = 0;
    }
  }
}

// =============================================================================
// Backlight Smoother + Native 35 FPS Backlight Double-Pulse
// =============================================================================
static void updateBacklight(uint32_t now_ms, bool is_standby, bool is_unplugged) {
  float target = (is_standby || is_unplugged) ? (float)g_st.standby_br : (float)g_st.active_br;
  if (g_flash_active) {
    float dt = (float)(now_ms - g_flash_start_ms) / 1000.0f;
    if (dt >= 1.3f) {
      g_flash_active = false;
    } else {
      // Smooth sine double-pulse: peak at 0.20s, dip at 0.55s, peak at 0.90s
      float wave = 0.5f - 0.5f * cosf(dt * 2.0f * (float)M_PI / 0.65f);
      float pulse_br = 105.0f + 147.0f * wave;
      applyBacklightHardware((uint8_t)constrain((int)pulse_br, 20, 255));
      g_cur_br = target;
      return;
    }
  }
  g_cur_br += (target - g_cur_br) * 0.14f;
  applyBacklightHardware((uint8_t)constrain((int)roundf(g_cur_br), 8, 255));
}

// =============================================================================
// Main Setup & 35+ FPS Render Loop
// =============================================================================
void setup() {
  Serial.setRxBufferSize(4096);
  Serial.setTxBufferSize(512);
  Serial.begin(115200);
  delay(150);

  loadConfig();
  initLedLuts();
  initFonts();
  initBacklightPWM();
  reinitDisplay();

  // Subscribe loopTask to ESP-IDF hardware Task Watchdog (auto-recovers on any hang)
  esp_task_wdt_add(NULL);

  g_last_pkt_ms = millis();
  g_fps_window_ms = millis();

  Serial.printf("GLANCE-DIY-NATIVE READY heap=%lu spr=%s\n",
                (unsigned long)ESP.getFreeHeap(), g_sprite_full ? "full" : "none");
  Serial.flush();
}

void loop() {
  esp_task_wdt_reset();
  pollSerialNonBlocking();

  static uint32_t last_frame_ms = 0;
  uint32_t now_ms = millis();
  if (now_ms - last_frame_ms < FRAME_TARGET_MS) {
    delay(1);
    return;
  }
  float dt_sec = (last_frame_ms == 0) ? 0.026f : fminf(0.15f, (float)(now_ms - last_frame_ms) / 1000.0f);
  last_frame_ms = now_ms;

  // Smooth spring/lerp accumulators at ~38 FPS
  g_disp_tok += (g_st.tok_s - g_disp_tok) * 0.22f;
  if (fabsf(g_st.tok_s - g_disp_tok) < 0.08f) g_disp_tok = g_st.tok_s;

  g_disp_zj_pct += ((float)g_st.zj_pct - g_disp_zj_pct) * 0.18f;

  // High-FPS mechanical cash-register odometer physics!
  // 1) During an authoritative SQLite deposit surge: smooth ease-out cubic cascade with exact landing
  // 2) While an Agent is actively streaming (tok_s > 0.5): continuous live tick-tick-tick accrual
  double prev_disp_tot = g_disp_tot;
  if (g_roll_dur_ms > 0) {
    uint32_t elapsed = now_ms - g_roll_start_ms;
    if (elapsed >= g_roll_dur_ms) {
      g_disp_tot = g_roll_to_tot;
      g_roll_dur_ms = 0;
    } else {
      float u = (float)elapsed / (float)g_roll_dur_ms;
      float inv = 1.0f - u;
      float eased = 1.0f - inv * inv * inv;  // Fast cash-register burst, tactile deceleration click!
      g_disp_tot = g_roll_from_tot + (g_roll_to_tot - g_roll_from_tot) * (double)eased;
    }
  } else if (g_host_online && g_disp_tok >= 0.5f) {
    // Live streaming micro-ticks so digits continuously click upward during generation!
    g_disp_tot += (double)g_disp_tok * (double)dt_sec;
    g_roll_to_tot = g_disp_tot;
  }
  g_tot_vel = (dt_sec > 0.001f) ? ((g_disp_tot - prev_disp_tot) / (double)dt_sec) : 0.0;

  // Check if host heartbeat timed out (e.g. MacBook unplugged from Thunderbolt dock)
  if (g_host_online && (now_ms - g_last_pkt_ms > HOST_OFFLINE_MS)) {
    g_host_online = false;
  }

  // Handle temporary !demo override (cleanly clear synthetic trigger when demo expires)
  bool demo_active = (g_force_mode[0] != '\0' && (int32_t)(g_force_until_ms - now_ms) > 0);
  if (!demo_active && g_force_mode[0] != '\0') {
    g_force_mode[0] = '\0';
    if (g_st.trig_seq == 0) {
      g_st.trig_kind[0] = '\0';
    }
  }

  float t_sec = (float)now_ms / 1000.0f;

  // Decide active screen
  bool unplugged = !g_host_online;
  bool has_trig  = (g_host_online && g_st.trig_kind[0] != '\0');
  bool show_trig = has_trig;
  if (has_trig && g_st.trig_alt) {
    // Persistent attention alerts cycle 7s alert <-> 3s cockpit
    float cyc = fmodf((float)(now_ms - g_trig_start_ms) / 1000.0f, 10.0f);
    show_trig = (cyc < 7.0f);
  }

  bool zj_working = (strcmp(g_st.zj_state, "work") == 0);
  bool docked_standby = (g_host_online && !has_trig && !zj_working && g_st.idle_sec >= STANDBY_IDLE_SEC);

  if (demo_active) {
    if (strcmp(g_force_mode, "standby") == 0) {
      unplugged = false; show_trig = false; docked_standby = true;
    } else if (strcmp(g_force_mode, "unplugged") == 0) {
      unplugged = true; show_trig = false; docked_standby = false;
    } else if (strcmp(g_force_mode, "agent_done") == 0) {
      unplugged = false; show_trig = true;
      copyStr(g_st.trig_kind, sizeof(g_st.trig_kind), "agent_done");
      copyStr(g_st.trig_title, sizeof(g_st.trig_title), "AGY 完成");
      copyStr(g_st.trig_sub, sizeof(g_st.trig_sub), "本轮耗时 24s");
      g_st.trig_badge[0] = '\0'; g_st.trig_pct = 85;
    } else if (strcmp(g_force_mode, "zhiji_done") == 0) {
      unplugged = false; show_trig = true;
      copyStr(g_st.trig_kind, sizeof(g_st.trig_kind), "zhiji_done");
      copyStr(g_st.trig_title, sizeof(g_st.trig_title), "转写完成");
      copyStr(g_st.trig_sub, sizeof(g_st.trig_sub), "新录音已入库");
      copyStr(g_st.trig_badge, sizeof(g_st.trig_badge), "可拔麦"); g_st.trig_pct = 85;
    } else if (strcmp(g_force_mode, "mic_eject") == 0) {
      unplugged = false; show_trig = true;
      copyStr(g_st.trig_kind, sizeof(g_st.trig_kind), "mic_eject");
      copyStr(g_st.trig_title, sizeof(g_st.trig_title), "可安全拔麦");
      copyStr(g_st.trig_sub, sizeof(g_st.trig_sub), "后台继续转写");
      g_st.trig_badge[0] = '\0'; g_st.trig_pct = 85;
    } else if (strcmp(g_force_mode, "wait") == 0) {
      unplugged = false; show_trig = true;
      copyStr(g_st.trig_kind, sizeof(g_st.trig_kind), "wait");
      copyStr(g_st.trig_title, sizeof(g_st.trig_title), "等你批准");
      copyStr(g_st.trig_sub, sizeof(g_st.trig_sub), "Codex · 确认部署");
      g_st.trig_badge[0] = '\0'; g_st.trig_pct = 100;
    }
  }

  updateBacklight(now_ms, docked_standby, unplugged);

  if (spr && g_sprite_full && lcd) {
    uint32_t td0 = micros();
    if (unplugged) {
      renderUnpluggedStandby(*spr, t_sec);
    } else if (show_trig) {
      renderTrigger(*spr, t_sec);
    } else if (docked_standby) {
      renderSystemStandby(*spr, t_sec);
    } else {
      renderCockpit(*spr, t_sec);
    }
    uint32_t td1 = micros();
    g_prof_draw_us = td1 - td0;
    pollSerialNonBlocking();
    spr->pushSprite(0, 0);
    g_prof_push_us = micros() - td1;
  } else if (lcd) {
    // Ultra-safe low-memory fallback if sprite allocation ever fails
    static uint32_t last_fb_ms = 0;
    if (now_ms - last_fb_ms > 2000) {
      last_fb_ms = now_ms;
      lcd->fillScreen(COL_BG);
      lcd->setTextDatum(MC_DATUM);
      lcd->setTextColor(COL_AMBER, COL_BG);
      lcd->drawString("LOW MEM FALLBACK", 120, 120);
    }
  }

  // Update measured FPS every 1s
  g_fps_frames++;
  if (now_ms - g_fps_window_ms >= 1000) {
    g_measured_fps = (float)g_fps_frames * 1000.0f / (float)(now_ms - g_fps_window_ms);
    g_fps_frames = 0;
    g_fps_window_ms = now_ms;
  }
}
