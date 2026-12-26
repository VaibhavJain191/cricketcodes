"""Secret GitHub Gist state sync for ephemeral GitHub Actions runners.

Syncs ONLY small operational state files under output/:
  - used_ig_posts.json
  - used_stories.json
  - used_urls.json
  - used_videos.json
  - reel_candidates.json
  - provider_usage.json
  - publish_log.jsonl
  - last_tick_meta.json

Environment variables:
  - GIST_ID        : Target secret GitHub Gist ID
  - GH_GIST_TOKEN  : Fine-grained PAT with gist read/write permission

Safety guarantees:
  - `pull` exits non-zero on missing credentials or any API/network error so a run
    never silently executes with empty dedup state and double-posts.
  - Missing optional files on a fresh placeholder Gist are tolerated cleanly.
  - `push` trims rolling lists (`publish_log.jsonl[-500:]`, `used_shortcodes[-500:]`,
    `used_ids[-200:]`) and enforces a strict < 900 KB per-file size limit (under Gist's 1 MB cap).
  - All error logs are scrubbed via `redact_secrets()`.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

import requests
from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parent.parent
OUTPUT_DIR = ROOT_DIR / "output"

load_dotenv(ROOT_DIR / ".env")

try:
    from pipeline.security import redact_secrets
except ImportError:
    from security import redact_secrets

SYNC_FILES = [
    "used_ig_posts.json",
    "used_stories.json",
    "used_urls.json",
    "used_videos.json",
    "used_photos.json",
    "reel_candidates.json",
    "provider_usage.json",
    "publish_log.jsonl",
    "last_tick_meta.json",
]

MAX_FILE_BYTES = 900 * 1024  # 900 KB hard ceiling (GitHub Gist caps at 1 MB)
MAX_PUBLISH_LOG_LINES = 500
MAX_USED_SHORTCODES = 500
MAX_USED_VIDEOS = 200
MAX_USED_PHOTOS = 300
GITHUB_API_VERSION = "2026-03-10"


def _gist_config() -> tuple[str, str, dict[str, str]]:
    gist_id = (os.getenv("GIST_ID") or "").strip()
    token = (os.getenv("GH_GIST_TOKEN") or "").strip()
    if not gist_id:
        raise RuntimeError("GIST_ID is not set in environment")
    if not token:
        raise RuntimeError("GH_GIST_TOKEN is not set in environment")
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": GITHUB_API_VERSION,
        "Content-Type": "application/json",
    }
    return gist_id, token, headers


def trim_state_files() -> None:
    """Trim rolling state files in-place before push so they stay well under 1 MB."""
    # 1. publish_log.jsonl -> last 500 lines
    log_path = OUTPUT_DIR / "publish_log.jsonl"
    if log_path.exists():
        lines = [ln for ln in log_path.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
        if len(lines) > MAX_PUBLISH_LOG_LINES:
            lines = lines[-MAX_PUBLISH_LOG_LINES:]
            log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            print(f"[state_sync] Trimmed publish_log.jsonl -> {len(lines)} lines")

    # 2. used_ig_posts.json -> used_shortcodes[-500:], history[-500:]
    ig_path = OUTPUT_DIR / "used_ig_posts.json"
    if ig_path.exists():
        try:
            data = json.loads(ig_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                changed = False
                sc = data.get("used_shortcodes")
                if isinstance(sc, list) and len(sc) > MAX_USED_SHORTCODES:
                    data["used_shortcodes"] = sc[-MAX_USED_SHORTCODES:]
                    changed = True
                hist = data.get("history")
                if isinstance(hist, list) and len(hist) > MAX_USED_SHORTCODES:
                    data["history"] = hist[-MAX_USED_SHORTCODES:]
                    changed = True
                if changed:
                    ig_path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
                    print(f"[state_sync] Trimmed used_ig_posts.json -> {MAX_USED_SHORTCODES} max entries")
        except Exception as exc:
            print(f"[state_sync] WARN: could not trim used_ig_posts.json ({redact_secrets(exc, max_len=180)})", file=sys.stderr)

    # 3. used_videos.json -> used_ids[-200:]
    vid_path = OUTPUT_DIR / "used_videos.json"
    if vid_path.exists():
        try:
            data = json.loads(vid_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                ids = data.get("used_ids")
                if isinstance(ids, list) and len(ids) > MAX_USED_VIDEOS:
                    data["used_ids"] = ids[-MAX_USED_VIDEOS:]
                    vid_path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
                    print(f"[state_sync] Trimmed used_videos.json -> {MAX_USED_VIDEOS} max IDs")
        except Exception as exc:
            print(f"[state_sync] WARN: could not trim used_videos.json ({redact_secrets(exc, max_len=180)})", file=sys.stderr)

    # 4. used_photos.json -> used_urls[-300:]
    photos_path = OUTPUT_DIR / "used_photos.json"
    if photos_path.exists():
        try:
            data = json.loads(photos_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                urls = data.get("used_urls")
                if isinstance(urls, list) and len(urls) > MAX_USED_PHOTOS:
                    data["used_urls"] = urls[-MAX_USED_PHOTOS:]
                    photos_path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
                    print(f"[state_sync] Trimmed used_photos.json -> {MAX_USED_PHOTOS} max URLs")
            elif isinstance(data, list) and len(data) > MAX_USED_PHOTOS:
                photos_path.write_text(
                    json.dumps({"used_urls": data[-MAX_USED_PHOTOS:]}, indent=2, ensure_ascii=False),
                    encoding="utf-8",
                )
                print(f"[state_sync] Trimmed used_photos.json -> {MAX_USED_PHOTOS} max URLs")
        except Exception as exc:
            print(f"[state_sync] WARN: could not trim used_photos.json ({redact_secrets(exc, max_len=180)})", file=sys.stderr)


def cmd_pull() -> int:
    gist_id, _, headers = _gist_config()
    url = f"https://api.github.com/gists/{gist_id}"
    try:
        resp = requests.get(url, headers=headers, timeout=30)
    except Exception as exc:
        print(f"[state_sync] ERROR pulling Gist: {redact_secrets(exc, max_len=180)}", file=sys.stderr)
        return 1

    if not resp.ok:
        print(
            f"[state_sync] ERROR: GitHub Gist GET returned HTTP {resp.status_code}: "
            f"{redact_secrets(resp.text, max_len=180)}",
            file=sys.stderr,
        )
        return 1

    payload = resp.json()
    files = payload.get("files") if isinstance(payload, dict) else None
    if not isinstance(files, dict):
        print("[state_sync] ERROR: Gist response missing 'files' dict", file=sys.stderr)
        return 1

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    pulled = 0
    missing = 0
    for name in SYNC_FILES:
        entry = files.get(name)
        if not isinstance(entry, dict):
            missing += 1
            continue
        content = entry.get("content")
        if entry.get("truncated") and entry.get("raw_url"):
            raw_resp = requests.get(str(entry["raw_url"]), headers=headers, timeout=30)
            if not raw_resp.ok:
                print(
                    f"[state_sync] ERROR fetching truncated {name}: HTTP {raw_resp.status_code}",
                    file=sys.stderr,
                )
                return 1
            content = raw_resp.text
        if content is None:
            missing += 1
            continue
        dest = OUTPUT_DIR / name
        dest.write_text(str(content), encoding="utf-8")
        pulled += 1
        print(f"[state_sync] Pulled {name} ({len(str(content).encode('utf-8'))} bytes)")

    print(f"[state_sync] Pull complete: {pulled} file(s) restored, {missing} optional file(s) absent.")
    return 0


def cmd_push() -> int:
    gist_id, _, headers = _gist_config()
    trim_state_files()

    files_payload: dict[str, dict[str, Any]] = {}
    for name in SYNC_FILES:
        path = OUTPUT_DIR / name
        if not path.exists():
            continue
        raw_bytes = path.read_bytes()
        size = len(raw_bytes)
        if size == 0:
            # Skip empty files; GitHub Gist rejects empty content strings on PATCH.
            continue
        if size >= MAX_FILE_BYTES:
            print(
                f"[state_sync] ERROR: {name} is {size} bytes (>= {MAX_FILE_BYTES} byte limit). "
                "Refusing to push oversized file.",
                file=sys.stderr,
            )
            return 1
        files_payload[name] = {"content": raw_bytes.decode("utf-8", errors="replace")}

    if not files_payload:
        print("[state_sync] No local state files to push.")
        return 0

    url = f"https://api.github.com/gists/{gist_id}"
    try:
        resp = requests.patch(url, headers=headers, json={"files": files_payload}, timeout=30)
    except Exception as exc:
        print(f"[state_sync] ERROR pushing Gist: {redact_secrets(exc, max_len=180)}", file=sys.stderr)
        return 1

    if not resp.ok:
        print(
            f"[state_sync] ERROR: GitHub Gist PATCH returned HTTP {resp.status_code}: "
            f"{redact_secrets(resp.text, max_len=180)}",
            file=sys.stderr,
        )
        return 1

    sizes_str = ", ".join(f"{k}={len(v['content'].encode('utf-8'))}B" for k, v in files_payload.items())
    print(f"[state_sync] Push complete ({len(files_payload)} file(s)): {sizes_str}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync @cricketcodes state files with a secret GitHub Gist.")
    parser.add_argument("action", choices=["pull", "push"], help="Direction to sync state files.")
    args = parser.parse_args()

    try:
        return cmd_pull() if args.action == "pull" else cmd_push()
    except Exception as exc:
        print(f"[state_sync] FATAL: {redact_secrets(exc, max_len=180)}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
