"""Bundle output/plan.json and output/timestamps.json into templates/reel_base/data.js.

This lets HyperFrames render templates/reel_base/index.html cleanly without CORS errors
on file:// URLs while keeping live fetch() fallback intact for preview servers.
"""

from __future__ import annotations

import json
import re
import shutil
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
PLAN_PATH = ROOT_DIR / "output" / "plan.json"
TIMESTAMPS_PATH = ROOT_DIR / "output" / "timestamps.json"
BRAND_THEME_PATH = ROOT_DIR / "brand" / "theme.css"
BRAND_LOGO_PATH = ROOT_DIR / "brand" / "logo.png"
VOICEOVER_PATH = ROOT_DIR / "output" / "voiceover.mp3"
TEMPLATE_DIR = ROOT_DIR / "templates" / "reel_base"
INDEX_HTML_PATH = TEMPLATE_DIR / "index.html"
ASSETS_DIR = TEMPLATE_DIR / "assets"
DATA_JS_PATH = TEMPLATE_DIR / "data.js"

OUTRO_BUFFER_SECONDS = 0.8


def compute_synced_duration(plan: dict, timestamps: dict) -> float:
    ts_duration = float(timestamps.get("duration_seconds") or 0.0)
    words = timestamps.get("words") or []
    last_word_end = float(words[-1].get("end") or 0.0) if words else 0.0
    voice_duration = max(ts_duration, last_word_end)
    if voice_duration > 0:
        return round(voice_duration + OUTRO_BUFFER_SECONDS, 2)
    return round(float(plan.get("duration_seconds") or 20.0), 2)


def scale_scenes(scenes: list[dict], target_duration: float, fallback_base: float) -> list[dict]:
    if not scenes:
        return scenes
    base_end = max(float(s.get("end") or 0.0) for s in scenes)
    base_duration = base_end if base_end > 0 else max(1.0, fallback_base)
    scale = target_duration / base_duration

    scaled: list[dict] = []
    for idx, scene in enumerate(scenes):
        copy = dict(scene)
        start = round(float(scene.get("start") or 0.0) * scale, 2)
        end = (
            target_duration
            if idx == len(scenes) - 1
            else round(float(scene.get("end") or 0.0) * scale, 2)
        )
        if scaled and start < scaled[-1]["end"]:
            start = scaled[-1]["end"]
        if end < start + 0.5:
            end = round(min(target_duration, start + 0.5), 2)
        copy["start"] = start
        copy["end"] = end
        scaled.append(copy)
    return scaled


def _update_element_timing(html: str, elem_id: str, start: float | None, duration: float) -> str:
    pattern = re.compile(rf'(<[^>]*\bid="{re.escape(elem_id)}"[^>]*>)', flags=re.S)

    def repl(match: re.Match[str]) -> str:
        tag = match.group(1)
        if start is not None:
            if re.search(r'\bdata-start="[^"]*"', tag):
                tag = re.sub(r'\bdata-start="[^"]*"', f'data-start="{start:.2f}"', tag)
            else:
                tag = tag[:-1] + f' data-start="{start:.2f}">'
        if re.search(r'\bdata-duration="[^"]*"', tag):
            tag = re.sub(r'\bdata-duration="[^"]*"', f'data-duration="{duration:.2f}"', tag)
        else:
            tag = tag[:-1] + f' data-duration="{duration:.2f}">'
        return tag

    return pattern.sub(repl, html, count=1)


def sync_index_html(total_duration: float, scaled_scenes: list[dict]) -> None:
    if not INDEX_HTML_PATH.exists():
        return
    html = INDEX_HTML_PATH.read_text(encoding="utf-8")
    html = _update_element_timing(html, "root", start=0.0, duration=total_duration)

    scene_id_by_type = {
        "hook": "scene-hook",
        "story": "scene-story",
        "stats": "scene-stats",
        "cta": "scene-outro",
    }
    for scene in scaled_scenes:
        elem_id = scene_id_by_type.get(scene.get("type", ""), scene.get("id", ""))
        if not elem_id:
            continue
        start = float(scene.get("start") or 0.0)
        dur = max(0.5, round(float(scene.get("end") or total_duration) - start, 2))
        html = _update_element_timing(html, elem_id, start=start, duration=dur)

    INDEX_HTML_PATH.write_text(html, encoding="utf-8")


def main() -> int:
    if not PLAN_PATH.exists():
        print(f"[prepare_reel] ERROR: Missing {PLAN_PATH}", file=sys.stderr)
        return 1

    plan = json.loads(PLAN_PATH.read_text(encoding="utf-8"))
    timestamps = (
        json.loads(TIMESTAMPS_PATH.read_text(encoding="utf-8"))
        if TIMESTAMPS_PATH.exists()
        else {"duration_seconds": plan.get("duration_seconds", 20), "words": []}
    )

    total_duration = compute_synced_duration(plan, timestamps)
    raw_duration = float(plan.get("duration_seconds") or 20.0)
    scaled_scenes = scale_scenes(plan.get("scenes") or [], total_duration, raw_duration)

    bundled_plan = dict(plan)
    bundled_plan["original_duration_seconds"] = raw_duration
    bundled_plan["duration_seconds"] = total_duration
    bundled_plan["outro_buffer_seconds"] = OUTRO_BUFFER_SECONDS
    bundled_plan["scenes"] = scaled_scenes

    sync_index_html(total_duration, scaled_scenes)

    ASSETS_DIR.mkdir(parents=True, exist_ok=True)
    for src, dest_name in [
        (BRAND_THEME_PATH, "theme.css"),
        (BRAND_LOGO_PATH, "logo.png"),
        (VOICEOVER_PATH, "voiceover.mp3"),
    ]:
        if src.exists():
            shutil.copy2(src, ASSETS_DIR / dest_name)

    bundle = (
        "// Auto-generated by pipeline/prepare_reel.py — do not edit by hand.\n"
        f"window.__PLAN_DATA__ = {json.dumps(bundled_plan, indent=2, ensure_ascii=False)};\n"
        f"window.__TIMESTAMPS_DATA__ = {json.dumps(timestamps, indent=2, ensure_ascii=False)};\n"
    )
    DATA_JS_PATH.parent.mkdir(parents=True, exist_ok=True)
    DATA_JS_PATH.write_text(bundle, encoding="utf-8")
    print(
        f"[prepare_reel] Synced duration to {total_duration:.2f}s "
        f"(voiceover + {OUTRO_BUFFER_SECONDS:.1f}s buffer) & scaled {len(scaled_scenes)} scenes -> {TEMPLATE_DIR}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
