"""End-to-end orchestrator for Cricket IG Studio.

Runs:
  1. pipeline/fetch_news.py
  2. pipeline/run_agents.py
  3. pipeline/voice_sync.py
  4. pipeline/prepare_reel.py
  5. npx hyperframes render --output output/final_reel.mp4 (optional, --render)
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
TEMPLATE_HTML = ROOT_DIR / "templates" / "reel_base" / "index.html"
FINAL_VIDEO = ROOT_DIR / "output" / "final_reel.mp4"


def _build_render_env() -> dict[str, str]:
    env = os.environ.copy()
    if not shutil.which("ffmpeg"):
        local_app = os.environ.get("LOCALAPPDATA", "")
        if local_app:
            winget_root = Path(local_app) / "Microsoft" / "WinGet" / "Packages"
            matches = list(winget_root.glob("Gyan.FFmpeg*/ffmpeg-*/bin/ffmpeg.exe"))
            if matches:
                bin_dir = matches[0].parent
                env["HYPERFRAMES_FFMPEG_PATH"] = str(matches[0])
                ffprobe = bin_dir / "ffprobe.exe"
                if ffprobe.exists():
                    env["HYPERFRAMES_FFPROBE_PATH"] = str(ffprobe)
                env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
    return env


def run_step(
    cmd: list[str],
    label: str,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> None:
    print(f"\n=== {label} ===")
    print("  >", " ".join(cmd))
    result = subprocess.run(cmd, cwd=cwd or ROOT_DIR, env=env)
    if result.returncode != 0:
        raise SystemExit(result.returncode)


def main() -> int:
    parser = argparse.ArgumentParser(description="Run full Cricket IG Studio pipeline.")
    parser.add_argument("--mock", action="store_true", help="Use bundled sample cricket news.")
    parser.add_argument("--provider", choices=["auto", "gemini", "openai", "local"], default="auto")
    parser.add_argument("--estimate-only", action="store_true", help="Use estimated word timestamps (skip TTS/Whisper).")
    parser.add_argument("--render", action="store_true", help="Invoke npx hyperframes render to output/final_reel.mp4.")
    args = parser.parse_args()

    py = sys.executable

    fetch_cmd = [py, "-u", "pipeline/fetch_news.py"]
    if args.mock:
        fetch_cmd.append("--mock")
    run_step(fetch_cmd, "1. Research & Source Clustering")

    agents_cmd = [py, "-u", "pipeline/run_agents.py", "--provider", args.provider]
    run_step(agents_cmd, "2. Writer + 3-Reviewer Agent Loop")

    voice_cmd = [py, "-u", "pipeline/voice_sync.py"]
    if args.estimate_only:
        voice_cmd.append("--estimate-only")
    run_step(voice_cmd, "3. Voice Synthesis & Word Timestamps")

    run_step([py, "-u", "pipeline/prepare_reel.py"], "4. Bundle Data into HyperFrames Template")

    if args.render:
        npx_bin = shutil.which("npx") or "npx"
        render_cmd = [
            npx_bin,
            "hyperframes",
            "render",
            "--output",
            str(FINAL_VIDEO),
        ]
        run_step(render_cmd, "5. HyperFrames Render", cwd=TEMPLATE_HTML.parent, env=_build_render_env())
    else:
        print("\n=== Next Step: Render Final Video ===")
        print(
            "  npx hyperframes render -c templates/reel_base/index.html "
            "--output output/final_reel.mp4"
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
