"""Unified jitter-proof IST tick dispatcher for GitHub Actions + cron-job.org.

Schedule rules evaluated against current IST (UTC+05:30) and output/last_tick_meta.json:
  - 08:00–23:59 IST (every ~10 min):
      * watch_web_news.py --once --max-age-hours 2
      * watch_ig_pages.py --once --group priority --max-age-hours 2
  - 00:00–07:59 IST:
      * watch_web_news.py --once --max-age-hours 3
      * watch_ig_pages.py --once --group priority --max-age-hours 3
      ONLY if >= 55 min elapsed since last_priority_night_utc.
  - 08:00–22:00 IST:
      * watch_ig_pages.py --once --group official --max-age-hours 4
      ONLY if >= 115 min elapsed since last_official_utc.
  - 08:00–23:59 IST:
      * watch_ig_pages.py --once --group reels --reel-window-mins 180 --reel-min-age-mins 15 --rank-by velocity --max-reels 1
      ONLY if >= 55 min elapsed since last_reels_utc.
  - 09:00–22:59 IST:
      * watch_trending.py --once --max-age-hours 6 --max-items 1
      ONLY if >= 175 min elapsed since last_trending (~every 3h).

Caps per tick: max 1 Reel + max 2 Posts (keeps runs comfortably under 10 min).
Shared lock: output/.pipeline.lock (sets CRICKETCODES_LOCK_HELD=1 for children).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
OUTPUT_DIR = ROOT_DIR / "output"
META_PATH = OUTPUT_DIR / "last_tick_meta.json"
IST_TZ = timezone(timedelta(hours=5, minutes=30))

MAX_POSTS_PER_TICK = 2
NIGHT_MIN_GAP_MINS = 55
OFFICIAL_MIN_GAP_MINS = 115
REELS_MIN_GAP_MINS = 55
TRENDING_MIN_GAP_MINS = 175

try:
    from pipeline.dedup import pipeline_lock
    from pipeline.security import redact_secrets
except ImportError:
    from dedup import pipeline_lock
    from security import redact_secrets


def load_meta() -> dict[str, Any]:
    if not META_PATH.exists():
        return {}
    try:
        data = json.loads(META_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_meta(meta: dict[str, Any]) -> None:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    META_PATH.write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")


def _mins_since(meta: dict[str, Any], key: str, now_utc: datetime) -> float | None:
    raw = meta.get(key)
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if not dt.tzinfo:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(0.0, (now_utc - dt).total_seconds() / 60.0)
    except Exception:
        return None


def compute_due_lanes(
    now_utc: datetime,
    meta: dict[str, Any],
    force_lane: str | None = None,
) -> list[dict[str, Any]]:
    now_ist = now_utc.astimezone(IST_TZ)
    hour = now_ist.hour
    lanes: list[dict[str, Any]] = []

    if force_lane:
        if force_lane == "rss":
            lanes.append({"name": "rss", "max_age_hours": 2, "meta_key": "last_rss_utc"})
        elif force_lane == "priority":
            lanes.append({"name": "priority", "max_age_hours": 2, "meta_key": "last_priority_utc"})
        elif force_lane == "official":
            lanes.append({"name": "official", "max_age_hours": 4, "meta_key": "last_official_utc"})
        elif force_lane == "reels":
            lanes.append({"name": "reels", "meta_key": "last_reels_utc"})
        elif force_lane == "trending":
            lanes.append({"name": "trending", "max_age_hours": 6, "meta_key": "last_trending"})
        else:
            raise ValueError(f"Unknown force_lane: {force_lane}")
        return lanes

    # Daytime: 08:00–23:59 IST
    if 8 <= hour <= 23:
        lanes.append({"name": "rss", "max_age_hours": 2, "meta_key": "last_rss_utc"})
        lanes.append({"name": "priority", "max_age_hours": 2, "meta_key": "last_priority_utc"})
    else:
        # Nighttime: 00:00–07:59 IST (throttle to >= 55 min)
        gap = _mins_since(meta, "last_priority_night_utc", now_utc)
        if gap is None or gap >= NIGHT_MIN_GAP_MINS:
            lanes.append({"name": "rss", "max_age_hours": 3, "meta_key": "last_priority_night_utc"})
            lanes.append({"name": "priority", "max_age_hours": 3, "meta_key": "last_priority_night_utc"})

    # Official: 08:00–22:00 IST (every ~2h -> >= 115 min)
    if 8 <= hour <= 22:
        gap = _mins_since(meta, "last_official_utc", now_utc)
        if gap is None or gap >= OFFICIAL_MIN_GAP_MINS:
            lanes.append({"name": "official", "max_age_hours": 4, "meta_key": "last_official_utc"})

    # Reels: 08:00–23:59 IST (every ~1h -> >= 55 min)
    if 8 <= hour <= 23:
        gap = _mins_since(meta, "last_reels_utc", now_utc)
        if gap is None or gap >= REELS_MIN_GAP_MINS:
            lanes.append({"name": "reels", "meta_key": "last_reels_utc"})

    # Trending: 09:00–22:59 IST (conservative ~every 3h -> >= 175 min, capped at 1 item)
    if 9 <= hour <= 22:
        gap = _mins_since(meta, "last_trending", now_utc)
        if gap is None or gap >= TRENDING_MIN_GAP_MINS:
            lanes.append({"name": "trending", "max_age_hours": 6, "meta_key": "last_trending"})

    return lanes


def _build_lane_cmd(
    lane: dict[str, Any],
    *,
    publish: bool,
    dry_run: bool,
    post_budget: int,
) -> list[str]:
    name = lane["name"]
    if name == "rss":
        cmd = [
            sys.executable, "-u", "pipeline/watch_web_news.py",
            "--once",
            "--max-age-hours", str(lane["max_age_hours"]),
            "--max-items", str(max(1, post_budget)),
        ]
    elif name in {"priority", "official"}:
        cmd = [
            sys.executable, "-u", "pipeline/watch_ig_pages.py",
            "--once",
            "--group", name,
            "--max-age-hours", str(lane["max_age_hours"]),
            "--max-posts", str(max(1, post_budget)),
        ]
    elif name == "reels":
        cmd = [
            sys.executable, "-u", "pipeline/watch_ig_pages.py",
            "--once",
            "--group", "reels",
            "--reel-window-mins", "180",
            "--reel-min-age-mins", "15",
            "--rank-by", "velocity",
            "--max-reels", "1",
        ]
    elif name == "trending":
        cmd = [
            sys.executable, "-u", "pipeline/watch_trending.py",
            "--once",
            "--max-age-hours", str(lane.get("max_age_hours", 6)),
            "--max-items", "1",
        ]
    else:
        raise ValueError(f"Unsupported lane: {name}")

    if dry_run:
        cmd.append("--dry-run")
    elif publish:
        cmd.append("--publish")
    return cmd


def _run_child(cmd: list[str]) -> int:
    env = os.environ.copy()
    env["CRICKETCODES_LOCK_HELD"] = "1"
    proc = subprocess.Popen(
        cmd,
        cwd=ROOT_DIR,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )
    assert proc.stdout is not None
    for line in proc.stdout:
        print(line, end="", flush=True)
    return proc.wait()


def main() -> int:
    parser = argparse.ArgumentParser(description="Unified jitter-proof IST dispatcher for @cricketcodes.")
    parser.add_argument("--publish", action="store_true", help="Pass --publish to due lane scripts.")
    parser.add_argument("--dry-run", action="store_true", help="Print IST time, due lanes, and commands without publishing or mutating meta.")
    parser.add_argument(
        "--force-lane",
        choices=["rss", "priority", "official", "reels", "trending"],
        default=None,
        help="Run a single specific lane regardless of schedule.",
    )
    args = parser.parse_args()

    now_utc = datetime.now(timezone.utc)
    now_ist = now_utc.astimezone(IST_TZ)
    meta = load_meta()
    lanes = compute_due_lanes(now_utc, meta, force_lane=args.force_lane)

    print(f"[run_tick] Current IST: {now_ist.strftime('%Y-%m-%d %H:%M:%S IST')} (UTC: {now_utc.strftime('%Y-%m-%d %H:%M:%S UTC')})")
    print(f"[run_tick] Due lanes ({len(lanes)}): {[l['name'] for l in lanes]}")
    print(
        f"[run_tick] Last meta: "
        f"night={meta.get('last_priority_night_utc') or 'never'}, "
        f"official={meta.get('last_official_utc') or 'never'}, "
        f"reels={meta.get('last_reels_utc') or 'never'}, "
        f"trending={meta.get('last_trending') or 'never'}"
    )

    if not lanes:
        print("[run_tick] No lanes due this tick. Exiting cleanly.")
        return 0

    if args.dry_run:
        post_lanes = [l for l in lanes if l["name"] in {"rss", "priority", "official"}]
        per_lane_budget = 1 if len(post_lanes) >= 2 else MAX_POSTS_PER_TICK
        for lane in lanes:
            cmd = _build_lane_cmd(lane, publish=False, dry_run=True, post_budget=per_lane_budget)
            print(f"  [dry-run] Would run ({lane['name']}): {' '.join(cmd)}")
        return 0

    with pipeline_lock("run_tick") as acquired:
        if not acquired:
            return 0

        # Allocate max 2 posts across post lanes on a single tick so runs stay well within 10 min
        post_lanes = [l for l in lanes if l["name"] in {"rss", "priority", "official"}]
        per_lane_budget = 1 if len(post_lanes) >= 2 else MAX_POSTS_PER_TICK
        failures = 0

        for lane in lanes:
            name = lane["name"]
            cmd = _build_lane_cmd(lane, publish=args.publish, dry_run=False, post_budget=per_lane_budget)
            print(f"[run_tick] === Starting lane '{name}': {' '.join(cmd)} ===", flush=True)
            try:
                rc = _run_child(cmd)
            except Exception as exc:
                print(f"[run_tick] ERROR running lane '{name}': {redact_secrets(exc, max_len=180)}", file=sys.stderr)
                failures += 1
                continue

            if rc == 0:
                meta[lane["meta_key"]] = datetime.now(timezone.utc).isoformat()
                meta["last_tick_utc"] = datetime.now(timezone.utc).isoformat()
                save_meta(meta)
                print(f"[run_tick] Lane '{name}' completed cleanly (exit 0).", flush=True)
            else:
                print(f"[run_tick] ERROR: lane '{name}' exited {rc}", file=sys.stderr, flush=True)
                failures += 1

        meta["last_tick_ist"] = now_ist.strftime("%Y-%m-%d %H:%M:%S IST")
        save_meta(meta)
        return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
