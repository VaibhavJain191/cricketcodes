"""Branded 1080x1920 Reel overlay tool preserving original source video & audio.

Modes:
  1. Default free auto-fetch (--source yt, no --video):
     Reads config/video_sources.json, pulls each official cricket channel's YouTube RSS feed
     (https://www.youtube.com/feeds/videos.xml?channel_id=...), filters STRICTLY to videos
     published within the last --max-age-hours (default 48), prioritizes vertical YouTube Shorts
     (/shorts/ URLs or duration <= 60s), scores against output/news_clusters.json, skips any ID
     already in output/used_videos.json, downloads original video + audio via yt-dlp, and sets
     credit to the source channel name.
  2. Optional Instagram Reels mode (--source ig):
     If APIFY_API_TOKEN is set in .env, queries Apify's apify~instagram-reel-scraper actor for
     fresh Reels (last 48h) from instagram_pages in config/video_sources.json, downloads the
     newest unused Reel .mp4 with original audio, and sets credit to @<ig_username>.
  3. Manual mode (--video <local path or URL>):
     Uses the specified clip directly.

Overlay rendering uses Playwright + templates/reel_overlay.html + brand/theme.css (transparent
1080x1920 RGBA PNG, @cricketcodes branding) composited with WinGet ffmpeg.exe (-c:a copy).
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

import requests
from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parent.parent
OUTPUT_DIR = ROOT_DIR / "output"
CONFIG_PATH = ROOT_DIR / "config" / "video_sources.json"
TEMPLATE_PATH = ROOT_DIR / "templates" / "reel_overlay.html"
DEFAULT_CLUSTERS = OUTPUT_DIR / "news_clusters.json"
USED_VIDEOS_PATH = OUTPUT_DIR / "used_videos.json"
DEFAULT_OUTPUT = OUTPUT_DIR / "reel_overlay.mp4"
DEFAULT_CAPTION = OUTPUT_DIR / "reel_caption.txt"
TEMP_DOWNLOAD = OUTPUT_DIR / "_overlay_source.mp4"
TEMP_OVERLAY_PNG = OUTPUT_DIR / "_overlay_layer.png"
TEMP_HTML_PATH = OUTPUT_DIR / "_overlay_render.html"

DEFAULT_HANDLE = "@cricketcodes"
DEFAULT_TOP_MARGIN = 185
DEFAULT_BOTTOM_MARGIN = 410

load_dotenv(ROOT_DIR / ".env")

try:
    from pipeline.llm_client import call_llm_json
    from pipeline.make_post import (
        _enforce_exact_credit_line,
        format_final_caption_with_hashtags,
        format_source_credit,
    )
except ImportError:
    from llm_client import call_llm_json
    from make_post import (
        _enforce_exact_credit_line,
        format_final_caption_with_hashtags,
        format_source_credit,
    )

RSS_NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "yt": "http://www.youtube.com/xml/schemas/2015",
    "media": "http://search.yahoo.com/mrss/",
}

STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "has", "have",
    "in", "is", "it", "of", "on", "or", "that", "the", "to", "was", "were", "with",
    "after", "over", "into", "sets", "win", "wins", "match", "live", "news", "video",
}


def find_ffmpeg() -> str:
    found = shutil.which("ffmpeg")
    if found:
        return found
    local_app = os.environ.get("LOCALAPPDATA", "")
    if local_app:
        winget_root = Path(local_app) / "Microsoft" / "WinGet" / "Packages"
        matches = list(winget_root.glob("Gyan.FFmpeg*/ffmpeg-*/bin/ffmpeg.exe"))
        if matches:
            return str(matches[0])
    raise RuntimeError(
        "FFmpeg not found on PATH or in WinGet packages. Install via: winget install --id Gyan.FFmpeg -e"
    )


def find_ffprobe() -> str | None:
    found = shutil.which("ffprobe")
    if found:
        return found
    local_app = os.environ.get("LOCALAPPDATA", "")
    if local_app:
        winget_root = Path(local_app) / "Microsoft" / "WinGet" / "Packages"
        matches = list(winget_root.glob("Gyan.FFmpeg*/ffmpeg-*/bin/ffprobe.exe"))
        if matches:
            return str(matches[0])
    try:
        ff = Path(find_ffmpeg())
        sibling = ff.with_name("ffprobe.exe" if ff.suffix.lower() == ".exe" else "ffprobe")
        if sibling.exists():
            return str(sibling)
    except Exception:
        pass
    return None


def probe_media_info(path: Path) -> tuple[float | None, bool]:
    """Return (duration_seconds, has_audio_stream) via ffprobe."""
    ffprobe_bin = find_ffprobe()
    if not ffprobe_bin or not Path(path).exists():
        return None, False
    dur: float | None = None
    has_audio = False
    try:
        r_dur = subprocess.run(
            [ffprobe_bin, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
            capture_output=True,
            text=True,
            timeout=20,
        )
        raw_d = (r_dur.stdout or "").strip().splitlines()
        if r_dur.returncode == 0 and raw_d:
            val = float(raw_d[0].strip())
            if val > 0:
                dur = val
    except Exception:
        dur = None
    try:
        r_aud = subprocess.run(
            [ffprobe_bin, "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(path)],
            capture_output=True,
            text=True,
            timeout=20,
        )
        has_audio = r_aud.returncode == 0 and "audio" in (r_aud.stdout or "").lower()
    except Exception:
        has_audio = False
    return dur, has_audio


def trim_reel_video(input_path: Path, output_path: Path) -> tuple[Path, bool, str]:
    """Trim start & end of a Reel cleanly (env-configurable, safe 15%/side cap, 6s floor).

    Returns (effective_video_path, was_trimmed, status_note).
    Falls back cleanly to untrimmed input_path if FFmpeg/ffprobe fails or clip is too short.
    """
    enabled = (os.getenv("REEL_TRIM_ENABLED", "true").strip().lower() not in {"0", "false", "no", "off"})
    if not enabled:
        return input_path, False, "trim_disabled"

    def _env_float(name: str, default: float) -> float:
        raw = (os.getenv(name) or "").strip()
        if not raw:
            return default
        try:
            return max(0.0, float(raw))
        except ValueError:
            return default

    trim_start = _env_float("REEL_TRIM_START_SECS", 2.0)
    trim_end = _env_float("REEL_TRIM_END_SECS", 3.0)
    min_out = max(3.5, _env_float("REEL_MIN_OUTPUT_SECS", 6.0))

    in_path = Path(input_path)
    out_path = Path(output_path)
    total_dur, has_audio = probe_media_info(in_path)
    if total_dur is None:
        print(f"[reel_trim] Could not probe duration for {in_path.name}; passing through untrimmed.")
        return in_path, False, "probe_failed_passthrough"
    if total_dur <= min_out:
        print(f"[reel_trim] Skipping trim ({total_dur:.2f}s <= {min_out:.2f}s floor): {in_path.name}")
        return in_path, False, f"too_short_passthrough({total_dur:.2f}s)"

    # Cap each side at 15% of total duration so short highlights keep the main play
    cut_start = min(trim_start, total_dur * 0.15)
    cut_end = min(trim_end, total_dur * 0.15)
    out_dur = total_dur - cut_start - cut_end

    # Ensure output never drops below REEL_MIN_OUTPUT_SECS
    if out_dur < min_out:
        max_total_cut = max(0.0, total_dur - min_out)
        total_cut = cut_start + cut_end
        if total_cut <= 0.05 or max_total_cut <= 0.05:
            return in_path, False, f"min_floor_passthrough({total_dur:.2f}s)"
        scale = max_total_cut / total_cut
        cut_start *= scale
        cut_end *= scale
        out_dur = total_dur - cut_start - cut_end

    if cut_start < 0.05 and cut_end < 0.05:
        return in_path, False, "negligible_cut_passthrough"

    ffmpeg_bin = find_ffmpeg()
    in_place = in_path.resolve() == out_path.resolve()
    target = out_path.with_name(f".{out_path.stem}_trim_tmp.mp4") if in_place else out_path
    target.parent.mkdir(parents=True, exist_ok=True)

    cmd = [
        ffmpeg_bin, "-y",
        "-ss", f"{cut_start:.3f}",
        "-i", str(in_path),
        "-t", f"{out_dur:.3f}",
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-crf", "22",
        "-pix_fmt", "yuv420p",
        "-movflags", "+faststart",
    ]
    if has_audio:
        cmd.extend(["-c:a", "aac", "-b:a", "128k"])
    else:
        cmd.append("-an")
    cmd.append(str(target))

    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        if res.returncode != 0 or not target.exists() or target.stat().st_size <= 0:
            err_tail = (res.stderr or "")[-200:].replace("\n", " ")
            print(f"[reel_trim] WARN: FFmpeg trim failed (rc={res.returncode}): {err_tail}; falling back untrimmed.", file=sys.stderr)
            target.unlink(missing_ok=True)
            return in_path, False, f"ffmpeg_failed_fallback(rc={res.returncode})"

        new_dur, _ = probe_media_info(target)
        if new_dur is None or new_dur < max(1.0, min_out * 0.75):
            print(f"[reel_trim] WARN: Trimmed output duration invalid ({new_dur}); falling back untrimmed.", file=sys.stderr)
            target.unlink(missing_ok=True)
            return in_path, False, f"bad_output_duration({new_dur})"

        if in_place:
            os.replace(target, out_path)
            final_path = out_path
        else:
            final_path = target
        note = f"trimmed(in={total_dur:.2f}s,start={cut_start:.2f}s,end={cut_end:.2f}s,out={new_dur:.2f}s,audio={'aac' if has_audio else 'none'})"
        print(f"[reel_trim] {note} -> {final_path.name}")
        return final_path, True, note
    except Exception as exc:
        print(f"[reel_trim] WARN: Trim exception ({exc}); falling back untrimmed.", file=sys.stderr)
        target.unlink(missing_ok=True)
        return in_path, False, f"exception_fallback({type(exc).__name__})"


def yt_dlp_cmd() -> list[str]:
    found = shutil.which("yt-dlp")
    return [found] if found else [sys.executable, "-m", "yt_dlp"]


def find_playwright_executable() -> str | None:
    cache_root = Path.home() / ".cache" / "hyperframes" / "chrome"
    if cache_root.exists():
        matches = list(cache_root.glob("**/chrome-headless-shell.exe")) + list(cache_root.glob("**/chrome.exe"))
        if matches:
            return str(matches[0])
    return None


def load_video_sources() -> dict[str, Any]:
    if not CONFIG_PATH.exists():
        raise FileNotFoundError(f"Missing {CONFIG_PATH}")
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def load_used_videos() -> set[str]:
    if not USED_VIDEOS_PATH.exists():
        return set()
    try:
        data = json.loads(USED_VIDEOS_PATH.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return {str(x) for x in data}
        if isinstance(data, dict):
            return {str(x) for x in data.get("used_ids", [])}
    except Exception:
        pass
    return set()


def mark_video_used(video_id: str, meta: dict[str, Any]) -> None:
    used_ids: list[str] = []
    history: list[dict[str, Any]] = []
    if USED_VIDEOS_PATH.exists():
        try:
            existing = json.loads(USED_VIDEOS_PATH.read_text(encoding="utf-8"))
            if isinstance(existing, dict):
                used_ids = list(existing.get("used_ids", []))
                history = list(existing.get("history", []))
            elif isinstance(existing, list):
                used_ids = list(existing)
        except Exception:
            pass
    if video_id not in used_ids:
        used_ids.append(video_id)
    history.append(
        {
            "id": video_id,
            "processed_at": datetime.now(timezone.utc).isoformat(),
            **meta,
        }
    )
    USED_VIDEOS_PATH.parent.mkdir(parents=True, exist_ok=True)
    USED_VIDEOS_PATH.write_text(
        json.dumps({"used_ids": used_ids[-200:], "history": history[-100:]}, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )


def load_news_keywords(clusters_path: Path) -> tuple[str, set[str]]:
    if not clusters_path.exists():
        return "", set()
    try:
        data = json.loads(clusters_path.read_text(encoding="utf-8"))
        pool = data.get("verified_clusters") or data.get("all_clusters") or []
        if not pool:
            return "", set()
        top_headline = str(pool[0].get("headline") or "")
        text = " ".join(
            f"{c.get('headline', '')} {' '.join(c.get('shared_keywords', []))}"
            for c in pool[:5]
        )
        tokens = {
            w for w in re.findall(r"[a-z0-9]+", text.lower())
            if len(w) > 2 and w not in STOPWORDS
        }
        return top_headline, tokens
    except Exception:
        return "", set()


def parse_iso_utc(raw: str) -> datetime:
    cleaned = raw.strip().replace("Z", "+00:00")
    dt = datetime.fromisoformat(cleaned)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def fetch_channel_rss_entries(channel_name: str, channel_id: str) -> list[dict[str, Any]]:
    rss_url = f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
    try:
        resp = requests.get(rss_url, headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
        resp.raise_for_status()
        root = ET.fromstring(resp.content)
    except Exception as exc:
        print(f"[make_reel_overlay] WARN: RSS failed for {channel_name} ({exc})", file=sys.stderr)
        return []

    entries: list[dict[str, Any]] = []
    for entry in root.findall("atom:entry", RSS_NS):
        vid_el = entry.find("yt:videoId", RSS_NS)
        title_el = entry.find("atom:title", RSS_NS)
        pub_el = entry.find("atom:published", RSS_NS)
        link_el = entry.find("atom:link", RSS_NS)
        media_group = entry.find("media:group", RSS_NS)
        desc_el = media_group.find("media:description", RSS_NS) if media_group is not None else None

        vid_id = vid_el.text.strip() if vid_el is not None and vid_el.text else ""
        title = title_el.text.strip() if title_el is not None and title_el.text else ""
        pub_raw = pub_el.text.strip() if pub_el is not None and pub_el.text else ""
        href = link_el.attrib.get("href", "") if link_el is not None else ""
        desc = (desc_el.text or "").strip() if desc_el is not None else ""

        if not vid_id or not pub_raw:
            continue
        if not href:
            href = f"https://www.youtube.com/watch?v={vid_id}"

        try:
            pub_dt = parse_iso_utc(pub_raw)
        except Exception:
            continue

        is_short_url = "/shorts/" in href.lower()
        entries.append(
            {
                "id": vid_id,
                "channel": channel_name,
                "title": title,
                "description": desc[:400],
                "url": href,
                "published_at": pub_dt,
                "published_iso": pub_dt.isoformat(),
                "is_short_url": is_short_url,
            }
        )
    return entries


def _probe_duration_ytdlp(url: str) -> float | None:
    try:
        res = subprocess.run(
            [*yt_dlp_cmd(), "--dump-json", "--skip-download", "--no-warnings", url],
            capture_output=True,
            text=True,
            timeout=30,
        )
        for line in res.stdout.splitlines():
            if line.strip().startswith("{"):
                info = json.loads(line)
                dur = info.get("duration")
                return float(dur) if dur is not None else None
    except Exception:
        return None
    return None


def auto_fetch_fresh_youtube_clip(
    clusters_path: Path,
    max_age_hours: int = 48,
) -> tuple[Path, str, str, dict[str, Any], int | None]:
    sources = load_video_sources()
    channels = sources.get("youtube_channels") or []
    used_ids = load_used_videos()
    _, news_tokens = load_news_keywords(clusters_path)
    cutoff = datetime.now(timezone.utc) - timedelta(hours=max_age_hours)

    fresh: list[dict[str, Any]] = []
    for ch in channels:
        name = ch.get("name", "Cricket")
        cid = ch.get("channel_id", "")
        if not cid:
            continue
        entries = fetch_channel_rss_entries(name, cid)
        recent = [e for e in entries if e["published_at"] >= cutoff and e["id"] not in used_ids]
        print(f"[make_reel_overlay] RSS {name}: {len(recent)} fresh unused videos in last {max_age_hours}h")
        fresh.extend(recent)

    if not fresh:
        raise RuntimeError(
            f"No unused YouTube videos found within the last {max_age_hours} hours across configured channels."
        )

    # Score candidates: Shorts URL boost + news keyword overlap + recency
    now = datetime.now(timezone.utc)
    for item in fresh:
        text_tokens = {
            w for w in re.findall(r"[a-z0-9]+", f"{item['title']} {item['description']}".lower())
            if len(w) > 2 and w not in STOPWORDS
        }
        overlap = len(text_tokens & news_tokens)
        age_hours = max(0.0, (now - item["published_at"]).total_seconds() / 3600.0)
        recency_score = max(0.0, (max_age_hours - age_hours) / max(1.0, max_age_hours))
        short_bonus = 6.0 if item["is_short_url"] else 0.0
        item["score"] = short_bonus + (overlap * 1.5) + recency_score
        item["keyword_overlap"] = overlap

    fresh.sort(key=lambda x: (x["score"], x["published_at"]), reverse=True)

    # Build ordered download queue: true Shorts URLs first, then <=60s clips, then top remaining
    short_url_items = [c for c in fresh if c["is_short_url"]]
    other_items = [c for c in fresh if not c["is_short_url"]]
    ordered_candidates = short_url_items + other_items

    for candidate in ordered_candidates[:12]:
        dur = candidate.get("duration")
        if not candidate["is_short_url"] and dur is None:
            dur = _probe_duration_ytdlp(candidate["url"])
            candidate["duration"] = dur

        trim_seconds: int | None = None
        if not candidate["is_short_url"] and (dur is None or dur > 60):
            # Keep trying to find a true <=60s clip first if we haven't checked enough
            if any(c.get("is_short_url") for c in ordered_candidates[:12]) and candidate is not ordered_candidates[-1]:
                pass
            trim_seconds = 45

        print(
            f"[make_reel_overlay] Trying fresh clip:\n"
            f"  Channel   : {candidate['channel']}\n"
            f"  Title     : {candidate['title']}\n"
            f"  Published : {candidate['published_iso']}\n"
            f"  URL       : {candidate['url']}\n"
            f"  Video ID  : {candidate['id']}\n"
            f"  Short URL : {candidate['is_short_url']} | Duration: {dur}s"
        )

        try:
            video_path = download_video_if_url(candidate["url"])
        except Exception as exc:
            print(
                f"[make_reel_overlay] WARN: Skipping {candidate['id']} ({exc}). Trying next fresh clip...",
                file=sys.stderr,
            )
            continue

        if trim_seconds:
            print(
                f"[make_reel_overlay] Clip exceeds 60s; trimming output to {trim_seconds}s."
            )

        topic = f"{candidate['title']}. {candidate['description'][:180]}".strip()
        meta = {
            "source": "youtube_rss",
            "channel": candidate["channel"],
            "title": candidate["title"],
            "url": candidate["url"],
            "published_at": candidate["published_iso"],
        }
        return video_path, topic, candidate["channel"], {"id": candidate["id"], **meta}, trim_seconds

    raise RuntimeError(
        f"All top fresh candidates from the last {max_age_hours}h failed to download (e.g. geo-restricted)."
    )


def auto_fetch_fresh_instagram_reel(max_age_hours: int = 48) -> tuple[Path, str, str, dict[str, Any], int | None]:
    token = os.getenv("APIFY_API_TOKEN", "").strip()
    if not token:
        raise RuntimeError(
            "APIFY_API_TOKEN is not set in .env. Set APIFY_API_TOKEN to use --source ig, or omit --source ig for free YouTube RSS mode."
        )

    sources = load_video_sources()
    pages = sources.get("instagram_pages") or []
    if not pages:
        raise RuntimeError("No instagram_pages configured in config/video_sources.json")

    used_ids = load_used_videos()
    cutoff = datetime.now(timezone.utc) - timedelta(hours=max_age_hours)

    actor_url = (
        f"https://api.apify.com/v2/acts/apify~instagram-reel-scraper/"
        f"run-sync-get-dataset-items?token={token}"
    )
    payload = {
        "username": pages,
        "resultsLimit": 10,
    }
    print(f"[make_reel_overlay] Querying Apify Instagram Reel Scraper for: {pages}")
    resp = requests.post(actor_url, json=payload, timeout=180)
    resp.raise_for_status()
    items = resp.json()
    if not isinstance(items, list):
        raise RuntimeError("Unexpected Apify response format.")

    fresh: list[dict[str, Any]] = []
    for item in items:
        video_url = item.get("videoUrl")
        rid = str(item.get("id") or item.get("shortCode") or "")
        ts_raw = item.get("timestamp") or ""
        if not video_url or not rid or rid in used_ids or not ts_raw:
            continue
        try:
            dt = parse_iso_utc(str(ts_raw))
        except Exception:
            continue
        if dt >= cutoff:
            fresh.append({**item, "_dt": dt, "_id": rid})

    if not fresh:
        raise RuntimeError(f"No unused Instagram Reels found in the last {max_age_hours} hours.")

    fresh.sort(key=lambda x: x["_dt"], reverse=True)
    chosen = fresh[0]
    username = str(chosen.get("ownerUsername") or "instagram").lstrip("@")
    credit = f"@{username}"
    caption = str(chosen.get("caption") or f"Cricket Reel from {credit}").strip()

    TEMP_DOWNLOAD.parent.mkdir(parents=True, exist_ok=True)
    vid_resp = requests.get(str(chosen["videoUrl"]), stream=True, timeout=60)
    vid_resp.raise_for_status()
    with TEMP_DOWNLOAD.open("wb") as fh:
        for chunk in vid_resp.iter_content(chunk_size=1024 * 64):
            if chunk:
                fh.write(chunk)

    print(
        f"[make_reel_overlay] Selected fresh IG Reel:\n"
        f"  Account   : {credit}\n"
        f"  Published : {chosen['_dt'].isoformat()}\n"
        f"  Reel ID   : {chosen['_id']}"
    )
    meta = {
        "id": chosen["_id"],
        "source": "apify_ig",
        "channel": credit,
        "title": caption[:100],
        "url": chosen.get("url", ""),
        "published_at": chosen["_dt"].isoformat(),
    }
    return TEMP_DOWNLOAD, caption[:280], credit, meta, None


def download_video_if_url(video_arg: str) -> Path:
    if video_arg.startswith(("http://", "https://")):
        TEMP_DOWNLOAD.parent.mkdir(parents=True, exist_ok=True)
        if TEMP_DOWNLOAD.exists():
            TEMP_DOWNLOAD.unlink()
        cmd = [
            *yt_dlp_cmd(),
            "-f", "bv*[height<=1920][ext=mp4]+ba[ext=m4a]/b[ext=mp4]/b",
            "--merge-output-format", "mp4",
            "-o", str(TEMP_DOWNLOAD),
            video_arg,
        ]
        print(f"[make_reel_overlay] Downloading clip via yt-dlp: {video_arg}")
        res = subprocess.run(cmd)
        if res.returncode != 0 or not TEMP_DOWNLOAD.exists():
            raise RuntimeError(f"yt-dlp failed to download: {video_arg}")
        return TEMP_DOWNLOAD

    path = Path(video_arg)
    if not path.exists():
        raise FileNotFoundError(f"Video file not found: {path}")
    return path


def generate_overlay_copy(
    topic: str,
    credit: str,
    *,
    reel_category: str = "",
    featured_entities: list[str] | None = None,
    context_summary: str = "",
) -> dict[str, Any]:
    entities_str = ", ".join(featured_entities or []) if featured_entities else "(use source caption only)"
    system_prompt = (
        "You are a cricket social video editor creating ultra-punchy 2-5 word Reel overlay hooks "
        "and keyword-first, sendable Instagram Reel captions. Return valid JSON ONLY."
    )
    user_prompt = f"""Create overlay copy and 2026 reach/SEO caption metadata for a cricket Reel video.

TOPIC / SOURCE CAPTION: {topic}
CREDIT SOURCE: {credit}
REEL CATEGORY: {reel_category or "match_highlight"}
FEATURED ENTITIES: {entities_str}
VERIFIED CONTEXT SUMMARY: {context_summary or topic[:180]}

OVERLAY HEADLINE RULE:
- Crisp 2-5 word hook so viewers immediately understand the clip in the first 3 seconds (e.g., "STARC YORKER STUNS ROOT", "KOHLI 100 AT MCG").

CAPTION RULES (CRITICAL — ZERO HIDDEN TEXT, ZERO CLICKBAIT):
- Line 1 (<= 125 chars, shown before ...more): Lead immediately with the searchable player/team/franchise/match name + an 8-12 word factual context line grounded in VERIFIED CONTEXT SUMMARY.
- Lines 2-3: 1-2 concise factual context lines (strictly sourced — ZERO invented stats or numbers) explaining why this moment matters.
- Engagement / Send trigger: ONE natural debate prompt, question, or "Send this to a friend who..." line tied directly to the moment (never like-bait). If poll_question_options is non-null, this question MUST directly match those options.
- Credit line: Exact line `Credit: {credit}` right above the hashtags.
- Final line: 3-5 hashtags (MAX 5, never in a first comment): #CricketCodes + 2 specific player/team/franchise/tournament tags + 1-2 niche cricket tags (e.g., #CricketReels, #CricketHighlights). No hyphens/punctuation inside tags.

Return JSON ONLY with exact keys:
{{
  "badge": "2-word badge e.g. MATCH MOMENT",
  "headline": "crisp 2-5 word uppercase-ready hook",
  "audio_label": "clean label <= 60 chars e.g. 'IND vs AUS · Jasprit Bumrah' or null",
  "poll_question_options": ["Option 1 (<=25 chars)", "Option 2 (<=25 chars)"] or null,
  "caption": "full Instagram Reel caption following all rules above"
}}
"""
    data = call_llm_json(system_prompt, user_prompt, provider="gemini")
    try:
        from pipeline.publish_ig import sanitize_audio_name, sanitize_caption
    except ImportError:
        from publish_ig import sanitize_audio_name, sanitize_caption

    caption = str(data.get("caption", "")).strip()
    caption = format_final_caption_with_hashtags(
        caption,
        "Credit",
        credit,
        required_tag="#CricketCodes",
        fallback_tags=("#CricketReels", "#CricketNews"),
        max_hashtags=5,
    )
    data["caption"] = sanitize_caption(caption)
    data["audio_label"] = sanitize_audio_name(data.get("audio_label"))
    return data


def extract_reel_cover_jpeg(ffmpeg_bin: str, video_path: Path, cover_dest: Path, offset_s: float = 2.2) -> Path | None:
    """Grab one clean mid-hook frame (~2.2s, safely clamped) as 1080x1920 sRGB JPEG (q=90, <8MB)."""
    from PIL import Image, ImageCms
    import tempfile

    try:
        # Probe duration to stay safely inside clip length
        ffprobe_bin = shutil.which("ffprobe")
        if not ffprobe_bin:
            cand = Path(ffmpeg_bin).parent / "ffprobe.exe"
            ffprobe_bin = str(cand) if cand.exists() else None
        dur_s = None
        if ffprobe_bin:
            pr = subprocess.run(
                [ffprobe_bin, "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(video_path)],
                capture_output=True, text=True, timeout=15,
            )
            if pr.returncode == 0 and pr.stdout.strip():
                dur_s = float(pr.stdout.strip())
        safe_offset = min(offset_s, max(0.0, dur_s - 0.5)) if dur_s is not None else offset_s

        with tempfile.NamedTemporaryFile(suffix=".png", dir=OUTPUT_DIR, delete=False) as tf:
            tmp_png = Path(tf.name)
        try:
            res = subprocess.run(
                [ffmpeg_bin, "-y", "-ss", f"{safe_offset:.2f}", "-i", str(video_path), "-frames:v", "1", str(tmp_png)],
                capture_output=True, text=True, timeout=25,
            )
            if res.returncode != 0 or not tmp_png.exists():
                return None
            srgb_bytes = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
            with Image.open(tmp_png) as img:
                rgb = img.convert("RGB")
                if rgb.size != (1080, 1920):
                    rgb = rgb.resize((1080, 1920), Image.Resampling.LANCZOS)
                cover_dest.parent.mkdir(parents=True, exist_ok=True)
                rgb.save(cover_dest, format="JPEG", quality=90, optimize=True, icc_profile=srgb_bytes)
            print(f"[make_reel_overlay] Saved cover JPEG -> {cover_dest} ({cover_dest.stat().st_size / 1024:.0f} KB, ss={safe_offset:.2f}s)")
            return cover_dest
        finally:
            tmp_png.unlink(missing_ok=True)
    except Exception as exc:
        print(f"[make_reel_overlay] WARN: Cover frame extraction failed ({exc})", file=sys.stderr)
        return None


def render_overlay_png(
    badge: str,
    headline: str,
    credit: str,
    dest: Path,
    return_bboxes: bool = False,
) -> Path | tuple[Path, dict[str, tuple[int, int, int, int]]]:
    """Render templates/reel_overlay.html with Instagram-safe margins to a transparent 1080x1920 PNG."""
    from playwright.sync_api import sync_playwright

    template_html = TEMPLATE_PATH.read_text(encoding="utf-8")
    theme_uri = (ROOT_DIR / "brand" / "theme.css").resolve().as_uri()
    logo_uri = (ROOT_DIR / "brand" / "logo.png").resolve().as_uri()
    handle = os.getenv("OVERLAY_HANDLE", DEFAULT_HANDLE).strip() or DEFAULT_HANDLE
    top_margin = int(os.getenv("REEL_TOP_MARGIN", str(DEFAULT_TOP_MARGIN)) or DEFAULT_TOP_MARGIN)
    bottom_margin = int(os.getenv("REEL_BOTTOM_MARGIN", str(DEFAULT_BOTTOM_MARGIN)) or DEFAULT_BOTTOM_MARGIN)

    rendered = template_html.replace("../brand/theme.css", theme_uri)
    rendered = rendered.replace("../brand/logo.png", logo_uri)
    rendered = rendered.replace("--top-margin: 185px;", f"--top-margin: {top_margin}px;")
    rendered = rendered.replace("--bottom-margin: 410px;", f"--bottom-margin: {bottom_margin}px;")
    rendered = rendered.replace(
        '<span id="overlay-badge-text">CRICKET HIGHLIGHT</span>',
        f'<span id="overlay-badge-text">{html.escape(badge.upper())}</span>',
    )
    rendered = rendered.replace(
        '<h1 id="overlay-headline" class="overlay-headline">HEADLINE</h1>',
        f'<h1 id="overlay-headline" class="overlay-headline">{html.escape(headline)}</h1>',
    )
    rendered = rendered.replace(
        '<span id="overlay-credit" class="overlay-credit">Credit: Source</span>',
        f'<span id="overlay-credit" class="overlay-credit">Credit: {html.escape(credit)}</span>',
    )
    rendered = rendered.replace(
        '<span id="overlay-handle" class="overlay-handle">@cricketcodes</span>',
        f'<span id="overlay-handle" class="overlay-handle">{html.escape(handle.lower())}</span>',
    )

    TEMP_HTML_PATH.parent.mkdir(parents=True, exist_ok=True)
    TEMP_HTML_PATH.write_text(rendered, encoding="utf-8")

    dest.parent.mkdir(parents=True, exist_ok=True)
    fallback_exe = find_playwright_executable()

    bboxes: dict[str, tuple[int, int, int, int]] = {}
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch()
        except Exception:
            if not fallback_exe:
                raise
            print(f"[make_reel_overlay] Using cached browser: {fallback_exe}")
            browser = p.chromium.launch(executable_path=fallback_exe)
        page = browser.new_page(viewport={"width": 1080, "height": 1920}, device_scale_factor=1)
        page.goto(TEMP_HTML_PATH.resolve().as_uri(), wait_until="networkidle", timeout=30_000)
        page.wait_for_timeout(350)

        # Auto-size headline from 48px down to 40px so it stays <= 3 compact lines
        layout_info = page.evaluate("""() => {
            const h = document.getElementById('overlay-headline');
            let size = 48;
            while (size > 40) {
                h.style.fontSize = size + 'px';
                const lh = parseFloat(getComputedStyle(h).lineHeight) || (size * 1.04);
                const maxH = lh * 3.1;
                if (h.scrollHeight <= maxH) break;
                size -= 2;
            }
            const grab = (id) => {
                const el = document.getElementById(id);
                const r = el.getBoundingClientRect();
                return [Math.round(r.left), Math.round(r.top), Math.round(r.right), Math.round(r.bottom)];
            };
            return {
                fontSize: size,
                bboxes: {
                    tag_pill: grab('box-tag'),
                    logo: grab('box-logo'),
                    card: grab('box-card'),
                    headline: grab('overlay-headline'),
                    credit: grab('overlay-credit'),
                    handle: grab('overlay-handle'),
                }
            };
        }""")
        bboxes = {k: tuple(v) for k, v in layout_info["bboxes"].items()}
        print(
            f"[make_reel_overlay] Layout safe-zone (top={top_margin}px, bottom={bottom_margin}px, "
            f"headline_font={layout_info['fontSize']}px):"
        )
        for name, (x1, y1, x2, y2) in bboxes.items():
            print(f"  {name:<10}: ({x1}, {y1}, {x2}, {y2})  [w={x2 - x1}, h={y2 - y1}]")

        page.screenshot(path=str(dest), omit_background=True, full_page=False)
        browser.close()

    try:
        TEMP_HTML_PATH.unlink(missing_ok=True)
    except Exception:
        pass

    if return_bboxes:
        return dest, bboxes
    return dest


def composite_video(
    ffmpeg_bin: str,
    input_video: Path,
    overlay_png: Path,
    output_mp4: Path,
    trim_seconds: int | None = None,
) -> None:
    output_mp4.parent.mkdir(parents=True, exist_ok=True)

    filter_complex = (
        "[0:v]scale=1080:1920:force_original_aspect_ratio=increase,"
        "crop=1080:1920,boxblur=20:5,eq=brightness=-0.18[bg];"
        "[0:v]scale=1080:1920:force_original_aspect_ratio=decrease[fg];"
        "[bg][fg]overlay=(W-w)/2:(H-h)/2[base];"
        "[base][1:v]overlay=0:0[outv]"
    )

    cmd = [ffmpeg_bin, "-y", "-i", str(input_video), "-i", str(overlay_png)]
    if trim_seconds:
        cmd.extend(["-t", str(trim_seconds)])
    cmd.extend([
        "-filter_complex", filter_complex,
        "-map", "[outv]",
        "-map", "0:a?",
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-crf", "20",
        "-pix_fmt", "yuv420p",
        "-c:a", "copy",
        "-movflags", "+faststart",
        str(output_mp4),
    ])
    print(f"[make_reel_overlay] Running FFmpeg composite -> {output_mp4}")
    res = subprocess.run(cmd)
    if res.returncode != 0:
        cmd_aac = [c if c != "copy" else "aac" for c in cmd]
        res2 = subprocess.run(cmd_aac)
        if res2.returncode != 0:
            raise RuntimeError(f"FFmpeg failed with exit code {res2.returncode}")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Auto-fetch fresh (<48h) cricket clips and apply @cricketcodes branded overlay."
    )
    parser.add_argument("--video", default=None, help="Manual local .mp4 path or URL.")
    parser.add_argument("--source", choices=["yt", "ig"], default="yt", help="Auto-fetch source (default: yt RSS).")
    parser.add_argument("--max-age-hours", type=int, default=48, help="Only accept clips published within last N hours.")
    parser.add_argument("--topic", default=None, help="Topic/caption override for headline generation.")
    parser.add_argument("--credit", default=None, help="Credit override (auto-set from channel/@account if omitted).")
    parser.add_argument("--source-type", choices=["auto", "ig", "web", "rss", "x", "yt"], default="auto", help="Source type for canonical credit formatting.")
    parser.add_argument("--reel-category", default="", help="Verified Vision reel_category (match_highlight, player_moment, etc.).")
    parser.add_argument("--featured-entities", default="", help="Comma-separated featured players/teams/franchises.")
    parser.add_argument("--context-summary", default="", help="1-sentence factual context from Vision verification.")
    parser.add_argument("--clusters", type=Path, default=DEFAULT_CLUSTERS, help="Path to news_clusters.json.")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT, help="Output MP4 path.")
    parser.add_argument("--caption-out", type=Path, default=DEFAULT_CAPTION, help="Output caption txt path.")
    args = parser.parse_args()

    ffmpeg_bin = find_ffmpeg()
    trim_seconds: int | None = None
    used_meta: dict[str, Any] | None = None

    if args.video:
        source_video = download_video_if_url(args.video)
        topic = args.topic or "Cricket highlight moment"
        raw_credit = args.credit or "Original Creator"
        eff_source_type = args.source_type
    elif args.source == "ig":
        source_video, auto_topic, auto_credit, used_meta, trim_seconds = auto_fetch_fresh_instagram_reel(
            max_age_hours=args.max_age_hours
        )
        topic = args.topic or auto_topic
        raw_credit = args.credit or auto_credit
        eff_source_type = "ig" if args.source_type == "auto" else args.source_type
    else:
        source_video, auto_topic, auto_credit, used_meta, trim_seconds = auto_fetch_fresh_youtube_clip(
            args.clusters, max_age_hours=args.max_age_hours
        )
        topic = args.topic or auto_topic
        raw_credit = args.credit or auto_credit
        eff_source_type = "yt" if args.source_type == "auto" else args.source_type

    # Instagram non-recommendation cutoff: skip any Reel longer than 180s
    try:
        from pipeline.publish_ig import probe_video_duration_ms
    except ImportError:
        from publish_ig import probe_video_duration_ms
    dur_ms = probe_video_duration_ms(source_video)
    if dur_ms is not None and dur_ms > 180_000:
        print(f"[make_reel_overlay] SKIP_REASON=reel_too_long ({dur_ms / 1000:.1f}s > 180s cutoff)")
        return 0

    # Trim start & end cleanly before overlay/upload (safe 15%/side cap, 6s floor, fallback untrimmed)
    temp_trimmed: Path | None = None
    try:
        trimmed_candidate = args.output.with_name(f"{args.output.stem}_trimmed_tmp.mp4")
        effective_source, was_trimmed, trim_note = trim_reel_video(source_video, trimmed_candidate)
        if was_trimmed:
            temp_trimmed = effective_source

        credit = format_source_credit(eff_source_type, raw_credit)
        entities_list = [e.strip() for e in (args.featured_entities or "").split(",") if e.strip()]
        print(f"[make_reel_overlay] Generating headline & caption (Credit: {credit}, cat={args.reel_category or 'default'}, {trim_note})")
        copy = generate_overlay_copy(
            topic,
            credit,
            reel_category=args.reel_category,
            featured_entities=entities_list,
            context_summary=args.context_summary,
        )

        overlay_png = render_overlay_png(
            badge=str(copy.get("badge") or "CRICKET HIGHLIGHT"),
            headline=str(copy.get("headline") or topic[:60]),
            credit=credit,
            dest=TEMP_OVERLAY_PNG,
        )

        composite_video(ffmpeg_bin, effective_source, overlay_png, args.output, trim_seconds=trim_seconds)

        cover_path = args.output.with_name(f"{args.output.stem}_cover.jpg")
        saved_cover = extract_reel_cover_jpeg(ffmpeg_bin, args.output, cover_path, offset_s=2.2)

        if used_meta and used_meta.get("id"):
            mark_video_used(str(used_meta["id"]), {k: v for k, v in used_meta.items() if k != "id"})

        args.caption_out.parent.mkdir(parents=True, exist_ok=True)
        args.caption_out.write_text(copy["caption"], encoding="utf-8")

        meta_payload = {
            "badge": str(copy.get("badge") or "CRICKET HIGHLIGHT"),
            "headline": str(copy.get("headline") or topic[:60]),
            "audio_label": copy.get("audio_label"),
            "poll_question_options": copy.get("poll_question_options"),
            "cover_image_path": str(saved_cover) if saved_cover else None,
            "credit": credit,
            "trim_note": trim_note,
        }
        meta_path = args.output.with_suffix(".meta.json")
        meta_path.write_text(json.dumps(meta_payload, indent=2, ensure_ascii=False), encoding="utf-8")
    finally:
        if temp_trimmed is not None:
            try:
                temp_trimmed.unlink(missing_ok=True)
            except Exception:
                pass
        try:
            TEMP_OVERLAY_PNG.unlink(missing_ok=True)
        except Exception:
            pass

    print(f"[make_reel_overlay] Saved overlay video -> {args.output}")
    print(f"[make_reel_overlay] Saved caption txt   -> {args.caption_out}")
    print(f"[make_reel_overlay] Saved metadata      -> {meta_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
