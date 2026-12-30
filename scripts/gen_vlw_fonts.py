#!/usr/bin/env python3
"""
Generate LovyanGFX-compatible smooth anti-aliased VLW PROGMEM C headers
from local system fonts (or user-provided open-source TTF/OTF/TTC files).

By default, generated font headers stay local (gitignored) so proprietary OS fonts
such as macOS SF Mono / PingFang SC are never redistributed in the repository.
"""
from __future__ import annotations

import argparse
import glob
import os
import struct
import sys
from pathlib import Path

from PIL import Image, ImageFont

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT_DIR = ROOT / "firmware" / "src" / "fonts"

MONO_CANDIDATES = (
    # macOS
    "/System/Library/Fonts/SFNSMono.ttf",
    "/System/Library/Fonts/Menlo.ttc",
    "~/Library/Fonts/JetBrainsMono*Bold*.ttf",
    "/Library/Fonts/JetBrainsMono*Bold*.ttf",
    "/System/Library/Fonts/Supplemental/Courier New Bold.ttf",
    # Linux
    "/usr/share/fonts/**/JetBrainsMono*Bold*.ttf",
    "/usr/share/fonts/**/DejaVuSansMono-Bold.ttf",
    "/usr/share/fonts/**/LiberationMono-Bold.ttf",
    "/usr/share/fonts/**/NotoSansMono*Bold*.ttf",
    "/usr/share/fonts/**/UbuntuMono-B.ttf",
    # Windows
    "C:/Windows/Fonts/consolab.ttf",
    "C:/Windows/Fonts/CascadiaMono.ttf",
)

CJK_CANDIDATES = (
    # macOS (dynamically locate MobileAsset PingFang across macOS versions)
    "/System/Library/AssetsV2/com_apple_MobileAsset_Font*/*/AssetData/PingFang.ttc",
    "/System/Library/PrivateFrameworks/FontServices.framework/**/PingFang*.ttc",
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/System/Library/Fonts/Supplemental/Songti.ttc",
    # Linux
    "/usr/share/fonts/**/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/**/NotoSansSC-Bold.otf",
    "/usr/share/fonts/**/NotoSansSC-Bold.ttf",
    "/usr/share/fonts/**/Sarasa*SC*SemiBold.ttf",
    "/usr/share/fonts/**/wqy-zenhei.ttc",
    # Windows
    "C:/Windows/Fonts/msyhbd.ttc",
    "C:/Windows/Fonts/msyh.ttc",
)

ASCII_PRINTABLE = "".join(chr(c) for c in range(0x20, 0x7F))

CJK_UI_18 = (
    ASCII_PRINTABLE
    + "·…—°"
    + "周一二三四五六日天今昨"
    + "峰值总计消耗令牌用完成本轮耗时秒分小"
    + "准备就绪运行中执行工具生成输出空闲等待连接离坞待机屏幕系统电量充电"
    + "知迹导入拷贝转写分离声纹归属会话切分先验整理处理录音新已全部入库"
    + "可安全拔麦退出批准回答需要检查授权权限受限错误失败异常恢复暂停取消"
    + "完成继续后台桌面工作站无活动任务提示注意确认推送分支代码审查测试部署"
    + "编译构建网络断开重连离线同步实时监测数据概览状态活跃"
    + "麦卡读盘写组辨识未启休眠"
)

CJK_HEADLINE_30 = (
    " 0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz.-+/:!·"
    + "等你批准回答需要检查完成转写可安全拔麦授权知迹暂停错误失败注意提示录音入库就绪离坞待机"
)


def _discover_font(explicit: str | None, env_var: str, patterns: tuple[str, ...]) -> Path:
    override = explicit or os.environ.get(env_var)
    if override:
        p = Path(override).expanduser()
        if p.is_file():
            return p
        raise FileNotFoundError(f"Configured font path ({env_var}) not found: {p}")

    for raw in patterns:
        expanded = os.path.expanduser(raw)
        if any(ch in expanded for ch in ("*", "?", "[")):
            matches = sorted(glob.glob(expanded, recursive=True))
            for m in matches:
                mp = Path(m)
                if mp.is_file():
                    return mp
        else:
            p = Path(expanded)
            if p.is_file():
                return p

    raise FileNotFoundError(
        f"Could not auto-detect a suitable font. Set {env_var}=/path/to/font.ttf "
        f"or pass --mono-font / --cjk-font."
    )


def _detect_ttc_index(path: Path, prefer_family: tuple[str, ...], prefer_style: tuple[str, ...]) -> int:
    if path.suffix.lower() not in (".ttc", ".otc"):
        return 0
    best_idx = 0
    best_score = -1
    for idx in range(24):
        try:
            f = ImageFont.truetype(str(path), 18, index=idx)
            fam, style = f.getname()
        except Exception:
            break
        fam_l = (fam or "").lower()
        sty_l = (style or "").lower()
        score = 0
        for rank, pat in enumerate(prefer_family):
            if pat in fam_l:
                score += (len(prefer_family) - rank) * 20
                break
        for rank, pat in enumerate(prefer_style):
            if pat in sty_l:
                score += (len(prefer_style) - rank) * 5
                break
        if score > best_score:
            best_score = score
            best_idx = idx
    return best_idx


def load_font(
    path: Path,
    size: int,
    index: int = 0,
    variation: str | None = None,
) -> ImageFont.FreeTypeFont:
    font = ImageFont.truetype(str(path), size, index=index)
    if variation:
        for name in (variation, "Semibold", "Bold", "Medium"):
            try:
                font.set_variation_by_name(name)
                break
            except Exception:
                pass
    return font


def encode_vlw(font: ImageFont.FreeTypeFont, chars: str) -> tuple[bytes, dict]:
    ascent, descent = font.getmetrics()
    codepoints = sorted({ord(c) for c in chars if ord(c) <= 0xFFFF})

    records: list[tuple[int, int, int, int, int, int, bytes]] = []
    max_ascent = ascent
    max_descent = descent

    for cp in codepoints:
        ch = chr(cp)
        x_adv = max(1, min(255, int(round(font.getlength(ch)))))
        if cp == 0x20:
            records.append((cp, 0, 0, x_adv, 0, 0, b""))
            continue

        mask, (ox, oy) = font.getmask2(ch, mode="L", anchor="ls")
        w, h = mask.size
        if w == 0 or h == 0:
            records.append((cp, 0, 0, x_adv, 0, 0, b""))
            continue

        w = min(255, w)
        h = min(255, h)
        dx = max(-128, min(127, int(ox)))
        dy = int(-oy)  # upward distance from baseline to top of glyph bitmap
        if w != mask.size[0] or h != mask.size[1]:
            img = Image.new("L", mask.size)
            img.im.paste(mask, (0, 0) + mask.size)
            img = img.crop((0, 0, w, h))
            raw = img.tobytes()
        else:
            raw = bytes(mask)
        assert len(raw) == w * h

        if cp > 0xFF or (0x20 < cp < 0xA0 and cp != 0x7F):
            if dy > max_ascent and cp != 0x3000:
                max_ascent = dy
            if (h - dy) > max_descent and cp != 0x3000:
                max_descent = h - dy

        records.append((cp, h, w, x_adv, dy, dx, raw))

    y_adv = max(ascent + descent, max_ascent + max_descent)
    header = struct.pack(">6I", len(records), 11, y_adv, 0, abs(ascent), abs(descent))

    metric_table = bytearray()
    bitmaps = bytearray()
    for cp, h, w, x_adv, dy, dx, raw in records:
        metric_table.extend(struct.pack(">IIIIiiI", cp, h, w, x_adv, dy, dx, 0))
        bitmaps.extend(raw)

    blob = bytes(header + metric_table + bitmaps)
    stats = {
        "glyphs": len(records),
        "bytes": len(blob),
        "yAdvance": y_adv,
        "maxAscent": max_ascent,
        "maxDescent": max_descent,
    }
    return blob, stats


def write_c_header(out_path: Path, symbol: str, blob: bytes, comment: str) -> None:
    lines = [
        "#pragma once",
        "#include <pgmspace.h>",
        "#include <stdint.h>",
        f"// {comment}",
        f"static const uint8_t {symbol}[{len(blob)}] PROGMEM = {{",
    ]
    for i in range(0, len(blob), 16):
        chunk = blob[i : i + 16]
        lines.append("  " + ", ".join(f"0x{b:02X}" for b in chunk) + ",")
    lines.append("};")
    lines.append("")
    out_path.write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Generate smooth anti-aliased VLW PROGMEM font headers for ESP32-C3 firmware."
    )
    parser.add_argument("--mono-font", default=None, help="Path to monospace TTF/OTF/TTC font (or env GLANCE_MONO_FONT)")
    parser.add_argument("--mono-index", type=int, default=None, help="TTC subfont index for monospace font")
    parser.add_argument("--cjk-font", default=None, help="Path to CJK TTF/OTF/TTC font (or env GLANCE_CJK_FONT)")
    parser.add_argument("--cjk-index", type=int, default=None, help="TTC subfont index for CJK font")
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR, help="Output directory for font_*.h headers")
    args = parser.parse_args()

    mono_path = _discover_font(args.mono_font, "GLANCE_MONO_FONT", MONO_CANDIDATES)
    cjk_path = _discover_font(args.cjk_font, "GLANCE_CJK_FONT", CJK_CANDIDATES)

    mono_idx = (
        args.mono_index
        if args.mono_index is not None
        else _detect_ttc_index(mono_path, ("sf mono", "menlo", "jetbrains", "mono"), ("bold", "semibold", "regular"))
    )
    cjk_idx = (
        args.cjk_index
        if args.cjk_index is not None
        else _detect_ttc_index(
            cjk_path,
            ("pingfang sc", "noto sans cjk sc", "noto sans sc", "sarasa", "hiragino", "heiti", "yahei"),
            ("semibold", "bold", "medium", "regular"),
        )
    )

    mono_name = " ".join(load_font(mono_path, 16, index=mono_idx, variation="Bold").getname())
    cjk_name = " ".join(load_font(cjk_path, 18, index=cjk_idx).getname())
    print(f"Using Mono font: {mono_path} [index={mono_idx}] ({mono_name})")
    print(f"Using CJK  font: {cjk_path} [index={cjk_idx}] ({cjk_name})")

    args.out_dir.mkdir(parents=True, exist_ok=True)
    specs = [
        (
            "font_num_52.h",
            "FONT_NUM_52",
            load_font(mono_path, 52, index=mono_idx, variation="Bold"),
            " 0123456789:.-%",
            f"{mono_name} 52px (hero speed & standby clock)",
        ),
        (
            "font_mono_20.h",
            "FONT_MONO_20",
            load_font(mono_path, 20, index=mono_idx, variation="Bold"),
            ASCII_PRINTABLE + "·",
            f"{mono_name} 20px (rolling full-int tokens, agents, battery)",
        ),
        (
            "font_mono_16.h",
            "FONT_MONO_16",
            load_font(mono_path, 16, index=mono_idx, variation="Bold"),
            ASCII_PRINTABLE + "·",
            f"{mono_name} 16px (compact telemetry & CPU/MEM)",
        ),
        (
            "font_cjk_18.h",
            "FONT_CJK_18",
            load_font(cjk_path, 18, index=cjk_idx),
            CJK_UI_18,
            f"{cjk_name} 18px (UI labels, stages, dates)",
        ),
        (
            "font_cjk_30.h",
            "FONT_CJK_30",
            load_font(cjk_path, 30, index=cjk_idx),
            CJK_HEADLINE_30,
            f"{cjk_name} 30px (0.5m trigger headlines)",
        ),
    ]

    total_bytes = 0
    total_glyphs = 0
    for fname, sym, fnt, chars, desc in specs:
        blob, stats = encode_vlw(fnt, chars)
        write_c_header(args.out_dir / fname, sym, blob, f"{desc} | {stats}")
        total_bytes += stats["bytes"]
        total_glyphs += stats["glyphs"]
        print(f"  {fname:16s}  glyphs={stats['glyphs']:3d}  bytes={stats['bytes']:6d}  yAdv={stats['yAdvance']}")

    print(
        f"Total: {total_glyphs} glyphs, {total_bytes / 1024:.1f} KB Flash, "
        f"~{total_glyphs * 9 / 1024:.1f} KB RAM tables"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
