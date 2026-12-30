"""PlatformIO pre-build hook: generate local anti-aliased VLW font headers on demand."""
from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

Import("env")  # type: ignore[name-defined]  # noqa: F821

REQUIRED_HEADERS = (
    "font_num_52.h",
    "font_mono_20.h",
    "font_mono_16.h",
    "font_cjk_18.h",
    "font_cjk_30.h",
)


def _has_pillow(python_exe: str) -> bool:
    if python_exe == sys.executable:
        return importlib.util.find_spec("PIL") is not None
    if not Path(python_exe).exists():
        return False
    res = subprocess.run(
        [python_exe, "-c", "import PIL"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    return res.returncode == 0


def ensure_vlw_fonts() -> None:
    project_dir = Path(env["PROJECT_DIR"])  # type: ignore[name-defined]  # noqa: F821
    repo_root = project_dir.parent
    fonts_dir = project_dir / "src" / "fonts"
    gen_script = repo_root / "scripts" / "gen_vlw_fonts.py"

    force = os.environ.get("GLANCE_REGEN_FONTS") == "1"
    missing = [name for name in REQUIRED_HEADERS if not (fonts_dir / name).is_file()]
    if not force and not missing:
        return

    if not gen_script.is_file():
        print(f"[glance-diy] ERROR: Font generator script not found: {gen_script}", file=sys.stderr)
        env.Exit(1)  # type: ignore[name-defined]  # noqa: F821

    candidates: list[list[str]] = []
    if _has_pillow(sys.executable):
        candidates.append([sys.executable, str(gen_script)])

    venv_py = repo_root / "host" / ".venv" / "bin" / "python"
    if _has_pillow(str(venv_py)):
        candidates.append([str(venv_py), str(gen_script)])

    uv_bin = shutil.which("uv")
    if uv_bin:
        candidates.append([uv_bin, "run", "--with", "pillow", "python3", str(gen_script)])

    py3 = shutil.which("python3")
    if py3 and py3 != sys.executable and _has_pillow(py3):
        candidates.append([py3, str(gen_script)])

    if not candidates:
        print(
            "[glance-diy] ERROR: Missing generated VLW font headers in firmware/src/fonts/\n"
            "  No Python interpreter with Pillow (PIL) or `uv` was found.\n"
            "  Generate fonts manually with either:\n"
            "    uv run --with pillow python3 scripts/gen_vlw_fonts.py\n"
            "    pip install pillow && python3 scripts/gen_vlw_fonts.py",
            file=sys.stderr,
        )
        env.Exit(1)  # type: ignore[name-defined]  # noqa: F821

    cmd = candidates[0]
    print(f"[glance-diy] Generating local VLW font headers ({', '.join(missing or ['forced'])})...")
    res = subprocess.run(cmd, cwd=str(repo_root), check=False)
    if res.returncode != 0:
        print(
            f"[glance-diy] ERROR: Font generation failed (exit {res.returncode}).\n"
            "  You can pass explicit local TTF/TTC font paths via GLANCE_MONO_FONT and GLANCE_CJK_FONT,\n"
            "  or run: uv run --with pillow python3 scripts/gen_vlw_fonts.py --help",
            file=sys.stderr,
        )
        env.Exit(res.returncode)  # type: ignore[name-defined]  # noqa: F821


ensure_vlw_fonts()
