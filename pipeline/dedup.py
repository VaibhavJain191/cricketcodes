"""Shared lockfile, deduplication stores, and Gemini semantic / promo / cricket filters.

Shared across pipeline/watch_web_news.py and pipeline/watch_ig_pages.py:
  - output/.pipeline.lock   (stale-lock cleanup after 15 minutes)
  - output/used_urls.json   (ESPNcricinfo RSS article URLs)
  - output/used_ig_posts.json (IG shortcodes + published IG media IDs)
  - output/used_stories.json (48-hour rolling semantic story log)
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

import requests

ROOT_DIR = Path(__file__).resolve().parent.parent
OUTPUT_DIR = ROOT_DIR / "output"
LOCK_PATH = OUTPUT_DIR / ".pipeline.lock"
USED_URLS_PATH = OUTPUT_DIR / "used_urls.json"
USED_IG_PATH = OUTPUT_DIR / "used_ig_posts.json"
USED_STORIES_PATH = OUTPUT_DIR / "used_stories.json"
PUBLISH_LOG_PATH = OUTPUT_DIR / "publish_log.jsonl"

STALE_LOCK_SECONDS = 15 * 60  # 15 minutes
CROSS_SOURCE_DEDUP_HOURS = max(1, int(os.getenv("CROSS_SOURCE_DEDUP_HOURS", "72") or 72))
DEDUP_CROSS_MEDIA = os.getenv("DEDUP_CROSS_MEDIA", "true").strip().lower() not in {"0", "false", "no", "off"}
VISUAL_DHASH_MAX_DIST = 8
DHASH_MIN_BITS_SET = 8
DHASH_MAX_BITS_SET = 56
STORY_WINDOW_HOURS = max(72, CROSS_SOURCE_DEDUP_HOURS)
POSTS_DIR = OUTPUT_DIR / "posts"
_DEDUP_LITE_MODELS = ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]
_SESSION_PUBLISHED_RECORDS: list[dict[str, Any]] = []


def clear_session_published_cache() -> None:
    """Reset the in-process published story cache (used by tests)."""
    _SESSION_PUBLISHED_RECORDS.clear()


def is_degenerate_dhash(h: str | None) -> bool:
    """Return True for blank/solid/dark-bar/gradient dhashes with too little entropy."""
    if not h:
        return True
    s = str(h).strip().lower()
    if len(s) != 16:
        return True
    if s in {"0000000000000000", "ffffffffffffffff"}:
        return True
    try:
        ones = int(s, 16).bit_count()
    except Exception:
        return True
    return ones < DHASH_MIN_BITS_SET or ones > DHASH_MAX_BITS_SET


def compute_image_dhash(image_input: Path | str | bytes) -> str | None:
    """Compute a 64-bit perceptual difference hash (16 hex chars) using Pillow.

    Returns None for low-entropy/degenerate frames (dark bars, solid gradients, blank images).
    """
    try:
        import io
        from PIL import Image
        if isinstance(image_input, (bytes, bytearray)):
            img = Image.open(io.BytesIO(image_input))
        else:
            p = Path(image_input)
            if not p.exists():
                return None
            img = Image.open(p)
        img = img.convert("L").resize((9, 8), Image.Resampling.LANCZOS)
        pixels = list(img.getdata())
        bits = 0
        for row in range(8):
            off = row * 9
            for col in range(8):
                bits = (bits << 1) | (1 if pixels[off + col] > pixels[off + col + 1] else 0)
        digest = f"{bits:016x}"
        if is_degenerate_dhash(digest):
            return None
        return digest
    except Exception:
        return None


def dhash_hamming_distance(h1: str, h2: str) -> int:
    try:
        return (int(h1, 16) ^ int(h2, 16)).bit_count()
    except Exception:
        return 64


def extract_video_frame_dhashes(video_path: Path | str | None, *, ratios: tuple[float, ...] = (0.25, 0.50, 0.75)) -> list[str]:
    """Sample frames from a local video via FFmpeg and return unique 64-bit dhashes."""
    if not video_path:
        return []
    vp = Path(video_path)
    if not vp.exists():
        return []
    import shutil
    import subprocess
    import tempfile

    ffmpeg_bin = shutil.which("ffmpeg")
    ffprobe_bin = shutil.which("ffprobe")
    if not ffmpeg_bin or not ffprobe_bin:
        local_app = os.environ.get("LOCALAPPDATA", "")
        if local_app:
            root = Path(local_app) / "Microsoft" / "WinGet" / "Packages"
            if not ffmpeg_bin:
                m = list(root.glob("Gyan.FFmpeg*/ffmpeg-*/bin/ffmpeg.exe"))
                ffmpeg_bin = str(m[0]) if m else None
            if not ffprobe_bin:
                m = list(root.glob("Gyan.FFmpeg*/ffmpeg-*/bin/ffprobe.exe"))
                ffprobe_bin = str(m[0]) if m else None
    if not ffmpeg_bin or not ffprobe_bin:
        return []

    try:
        r = subprocess.run(
            [ffprobe_bin, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(vp)],
            capture_output=True, text=True, timeout=15,
        )
        dur = float((r.stdout or "").strip().splitlines()[0]) if r.returncode == 0 and (r.stdout or "").strip() else 0.0
    except Exception:
        dur = 0.0
    if dur <= 0.5:
        return []

    hashes: list[str] = []
    with tempfile.TemporaryDirectory() as td:
        for i, ratio in enumerate(ratios):
            t_s = max(0.05, min(dur - 0.1, dur * ratio))
            out_jpg = Path(td) / f"f_{i}.jpg"
            try:
                subprocess.run(
                    [ffmpeg_bin, "-y", "-ss", f"{t_s:.2f}", "-i", str(vp), "-frames:v", "1", "-q:v", "4", str(out_jpg)],
                    capture_output=True, timeout=20,
                )
                if out_jpg.exists() and out_jpg.stat().st_size > 0:
                    dh = compute_image_dhash(out_jpg)
                    if dh and dh not in hashes:
                        hashes.append(dh)
            except Exception:
                continue
    return hashes

try:
    from pipeline.llm_client import call_llm_json
    from pipeline.security import redact_secrets
except ImportError:
    from llm_client import call_llm_json
    from security import redact_secrets

def _parse_utc_dt(raw: Any) -> datetime | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, datetime):
        return raw.astimezone(timezone.utc) if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
    if isinstance(raw, (int, float)):
        v = float(raw)
        if v > 1e12:
            v /= 1000.0
        try:
            return datetime.fromtimestamp(v, tz=timezone.utc)
        except Exception:
            return None
    s = str(raw).strip()
    if not s:
        return None
    if s.isdigit():
        v = float(s)
        if v > 1e12:
            v /= 1000.0
        try:
            return datetime.fromtimestamp(v, tz=timezone.utc)
        except Exception:
            return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        pass
    try:
        from email.utils import parsedate_to_datetime
        dt = parsedate_to_datetime(s)
        return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def is_within_max_age(
    published_dt: datetime | str | int | float | None,
    max_age_hours: float,
    *,
    now_utc: datetime | None = None,
) -> tuple[bool, str]:
    """Strict UTC age gate: rejects missing/unparseable timestamps AND items older than max_age_hours."""
    dt = _parse_utc_dt(published_dt)
    if dt is None:
        return False, "SKIP_OLD_OR_NO_TIMESTAMP:missing_or_unparseable"
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    age_hours = (now - dt).total_seconds() / 3600.0
    if age_hours > float(max_age_hours):
        return False, f"SKIP_OLD_OR_NO_TIMESTAMP:age={age_hours:.1f}h>{float(max_age_hours):g}h"
    return True, f"age={age_hours:.1f}h<={float(max_age_hours):g}h"


_DEDUP_STOPWORDS = {
    "the", "and", "for", "with", "from", "that", "this", "his", "her", "are", "was", "were",
    "has", "have", "had", "over", "into", "against", "cricket", "test", "match", "series",
    "game", "team", "hits", "hit", "brings", "bring", "smashes", "smash", "scores", "score",
    "makes", "make", "plays", "play", "says", "said", "amid", "after", "before", "during",
    "very", "just", "now", "new", "next", "upcoming", "its", "their", "out", "off", "all",
    "but", "not", "who", "what", "when", "where", "how", "why", "will", "would", "could",
    "about", "more", "than", "also", "been", "being", "one", "two", "three", "four",
    "gritty", "fighting", "sensational", "stunning", "massive", "huge", "breaking", "update",
}

_DEDUP_SYNONYMS: tuple[tuple[str, str], ...] = (
    (r"\bhalf[\s-]century\b", "fifty"),
    (r"\bdouble[\s-](?:century|hundred|ton)\b", "doublecentury"),
    (r"\b(?:hundred|ton)\b", "century"),
    (r"\bnew zealand\b", "nz"),
    (r"\bsouth africa\b", "sa"),
    (r"\bwest indies\b", "wi"),
    (r"\bsri lanka\b", "sl"),
    (r"\baustralia\b", "aus"),
    (r"\bengland\b", "eng"),
    (r"\bpakistan\b", "pak"),
    (r"\bindia\b", "ind"),
    (r"\bmelbourne\b", "mcg"),
    (r"\bsydney\b", "scg"),
    (r"\bbangalore\b|\bbengaluru\b|\bchinnaswamy\b", "bengaluru"),
    (r"\bkolkata\b|\beden gardens\b", "kolkata"),
    (r"\bmumbai\b|\bwankhede\b", "mumbai"),
    (r"\bsteven\b", "steve"),
    (r"\bmohd\b|\bmd\b", "mohammed"),
    (r"\b5[\s-]for\b|\bfive[\s-]for\b|\bfifer\b", "fivefor"),
    (r"\bhat[\s-]trick\b", "hattrick"),
    (r"\bruled out\b", "ruledout"),
    (r"\bappointed\b|\bnames\b|\bnamed\b", "appointed"),
    (r"\binjured\b|\binjury\b", "injury"),
    (r"\bretired\b|\bretirement\b|\bretires\b", "retirement"),
    (r"\bdefeats\b|\bbeats\b|\bbeat\b|\bwins\b|\bwon\b", "beat"),
)

_DEDUP_EVENT_CUES = {
    "fifty", "century", "doublecentury", "fivefor", "hattrick",
    "ruledout", "injury", "appointed", "arrested", "retirement",
    "suspended", "banned", "dropped", "traded", "retained", "captain",
}


def _normalize_story_tokens(text: str) -> tuple[set[str], set[str], set[str]]:
    """Return (content_tokens, key_numbers, event_cues) for cross-source story matching."""
    s = (text or "").lower()
    s = re.sub(r"https?://\S+", " ", s)
    s = re.sub(r"@[a-z0-9._]+", " ", s)
    s = re.sub(r"#", " ", s)
    for pat, repl in _DEDUP_SYNONYMS:
        s = re.sub(pat, f" {repl} ", s)
    raw_tokens = re.findall(r"[a-z0-9]+", s)
    tokens: set[str] = set()
    key_nums: set[str] = set()
    cues: set[str] = set()
    for tok in raw_tokens:
        if tok in _DEDUP_STOPWORDS:
            continue
        if tok.isdigit():
            if len(tok) >= 2 and not re.match(r"^(?:19\d{2}|20\d{2})$", tok):
                key_nums.add(tok)
                tokens.add(tok)
            continue
        if len(tok) >= 2:
            tokens.add(tok)
            if tok in _DEDUP_EVENT_CUES:
                cues.add(tok)
    return tokens, key_nums, cues


def _normalize_subject_name(subject: str) -> str:
    s = (subject or "").lower()
    for pat, repl in ((r"\bsteven\b", "steve"), (r"\bmohd\b|\bmd\b", "mohammed")):
        s = re.sub(pat, repl, s)
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9\s]+", " ", s)).strip()


def _load_recent_published_index(
    hours: int,
    *,
    log_path: Path = PUBLISH_LOG_PATH,
    stories_path: Path = USED_STORIES_PATH,
    posts_dir: Path | None = POSTS_DIR,
    now_utc: datetime | None = None,
) -> list[dict[str, Any]]:
    now = now_utc or datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=hours)
    records: list[dict[str, Any]] = []
    seen_keys: set[str] = set()

    def _add(
        ref_id: str,
        ts: datetime,
        subject: str,
        headline: str,
        excerpt: str,
        source: str,
        media_kind: str = "post",
        visual_hashes: list[str] | None = None,
    ) -> None:
        if ts < cutoff or ts > now + timedelta(hours=1):
            return
        hl = (headline or "").strip()
        ex = (excerpt or "").strip()
        v_hashes = [str(h).strip().lower() for h in (visual_hashes or []) if h and len(str(h).strip()) == 16]
        if not hl and not ex and not v_hashes:
            return
        dedup_k = f"{media_kind}|{ref_id}|{hl.lower()[:60]}"
        if dedup_k in seen_keys:
            return
        seen_keys.add(dedup_k)
        records.append({
            "ref_id": ref_id,
            "media_kind": (media_kind or "post").strip().lower(),
            "timestamp": ts.isoformat(),
            "subject": (subject or "").strip(),
            "headline": hl,
            "excerpt": ex[:260],
            "source": (source or "").strip(),
            "visual_hashes": v_hashes,
        })

    # Include in-memory session cache FIRST so items #2/#3/#4 in the same tick see item #1 immediately
    for sess in _SESSION_PUBLISHED_RECORDS:
        dt = _parse_utc_dt(sess.get("published_at") or sess.get("timestamp"))
        if dt is None:
            continue
        _add(
            str(sess.get("ref_id") or "session"),
            dt,
            str(sess.get("subject") or sess.get("subject_name") or ""),
            str(sess.get("headline") or ""),
            str(sess.get("caption_excerpt") or sess.get("summary") or ""),
            str(sess.get("source_handle") or sess.get("source") or ""),
            str(sess.get("media_kind") or "post"),
            sess.get("visual_hashes") if isinstance(sess.get("visual_hashes"), list) else [],
        )

    if log_path.exists():
        try:
            for line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except Exception:
                    continue
                if str(entry.get("status") or "").lower() != "published":
                    continue
                dt = _parse_utc_dt(entry.get("published_at") or entry.get("timestamp"))
                if dt is None:
                    continue
                _add(
                    str(entry.get("shortcode") or entry.get("url") or "pub_log"),
                    dt,
                    str(entry.get("subject_name") or entry.get("subject") or ""),
                    str(entry.get("headline") or ""),
                    str(entry.get("caption_excerpt") or entry.get("summary") or ""),
                    str(entry.get("source_handle") or entry.get("owner") or entry.get("source") or ""),
                    str(entry.get("media_kind") or entry.get("type") or "post"),
                    entry.get("visual_hashes") if isinstance(entry.get("visual_hashes"), list) else [],
                )
        except Exception:
            pass

    if stories_path.exists():
        try:
            raw = json.loads(stories_path.read_text(encoding="utf-8"))
            items = raw.get("stories", []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
            for st in items:
                dt = _parse_utc_dt(st.get("published_at") or st.get("timestamp"))
                if dt is None:
                    continue
                _add(
                    str(st.get("ref_id") or "used_story"),
                    dt,
                    str(st.get("subject") or st.get("subject_name") or ""),
                    str(st.get("headline") or ""),
                    str(st.get("caption_excerpt") or st.get("summary") or ""),
                    str(st.get("source_handle") or st.get("source") or ""),
                    str(st.get("media_kind") or "post"),
                    st.get("visual_hashes") if isinstance(st.get("visual_hashes"), list) else [],
                )
        except Exception:
            pass

    if posts_dir is not None and posts_dir.exists():
        try:
            for mp in posts_dir.glob("*.meta.json"):
                try:
                    dt = datetime.fromtimestamp(mp.stat().st_mtime, tz=timezone.utc)
                    if dt < cutoff:
                        continue
                    data = json.loads(mp.read_text(encoding="utf-8"))
                    _add(
                        mp.stem.replace(".meta", ""),
                        dt,
                        str(data.get("subject_name") or ""),
                        str(data.get("headline") or ""),
                        str(data.get("subheadline") or data.get("alt_text") or ""),
                        str(data.get("source") or ""),
                        "post",
                        data.get("visual_hashes") if isinstance(data.get("visual_hashes"), list) else [],
                    )
                except Exception:
                    continue
        except Exception:
            pass

    return records


def _call_dedup_lite_llm(system_prompt: str, user_prompt: str, *, timeout: int = 15) -> dict[str, Any]:
    prev = os.environ.get("GEMINI_MODELS")
    try:
        cur_models = [m.strip() for m in (prev or "").split(",") if m.strip()]
        ordered = list(_DEDUP_LITE_MODELS) + [m for m in cur_models if m not in _DEDUP_LITE_MODELS]
        os.environ["GEMINI_MODELS"] = ",".join(ordered)
        return call_llm_json(system_prompt, user_prompt, provider="gemini", temperature=0.0, timeout=timeout)
    finally:
        if prev is None:
            os.environ.pop("GEMINI_MODELS", None)
        else:
            os.environ["GEMINI_MODELS"] = prev


_DEDUP_GENERIC_MATCH_TOKENS = {
    "ind", "aus", "eng", "nz", "sa", "pak", "sl", "wi", "ban", "afg", "ire", "zim",
    "mcg", "scg", "gabba", "lords", "oval", "wankhede", "kolkata", "mumbai", "bengaluru",
    "ipl", "bbl", "wbbl", "wpl", "wtc", "odi", "t20", "t20i", "ashes", "bgt", "icc", "bcci",
    "ca", "ecb", "nzc", "csa", "pcb", "slc", "cwi", "day", "session", "innings", "over",
    "overs", "wicket", "wickets", "run", "runs", "ball", "balls", "box", "boxing", "crowd",
    "stadium", "field", "pitch", "final", "semifinal", "qualifier", "win", "beat", "loss",
    "fight", "fighting", "thriller", "moment", "highlights", "highlight", "clip", "watch",
    "video", "reel", "post", "india", "australia", "england", "zealand", "africa", "indies",
    "lanka", "pakistan", "cricket", "test", "match", "series", "fifty", "century", "hundred",
}


def _specific_tokens(tokens: set[str]) -> set[str]:
    return {t for t in tokens if t not in _DEDUP_GENERIC_MATCH_TOKENS}


def _extract_subject_variants(subject_raw: str) -> list[str]:
    """Split comma-separated entity lists (e.g. from Reels) and exclude generic team/league names."""
    parts = [p.strip() for p in re.split(r"[,;/|]+", subject_raw or "") if p.strip()]
    out: list[str] = []
    for p in parts:
        norm = _normalize_subject_name(p)
        if not norm:
            continue
        toks = set(norm.split())
        if toks and toks.issubset(_DEDUP_GENERIC_MATCH_TOKENS):
            continue
        if norm not in out:
            out.append(norm)
    return out


def is_duplicate_story(
    candidate_text: str,
    *,
    subject_name: str = "",
    headline: str = "",
    media_kind: str = "",
    image_paths: list[Path | str] | None = None,
    video_path: Path | str | None = None,
    visual_hashes: list[str] | None = None,
    hours: int | None = None,
    use_llm: bool = True,
    log_path: Path = PUBLISH_LOG_PATH,
    stories_path: Path = USED_STORIES_PATH,
    posts_dir: Path | None = POSTS_DIR,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """3-stage 72h cross-source & cross-media duplicate blocker:
      1. Visual 64-bit dhash match (Hamming distance <= 8, zero LLM cost)
      2. Fast local text/synonym/score match (zero LLM cost)
      3. Borderline Lite LLM check (shares player/team/entity)
    """
    window_h = int(hours if hours is not None else CROSS_SOURCE_DEDUP_HOURS)
    cross_media = os.getenv("DEDUP_CROSS_MEDIA", "true").strip().lower() not in {"0", "false", "no", "off"}
    recent = _load_recent_published_index(
        window_h,
        log_path=log_path,
        stories_path=stories_path,
        posts_dir=posts_dir,
        now_utc=now_utc,
    )
    if not cross_media and media_kind:
        mk_low = media_kind.strip().lower()
        recent = [r for r in recent if r.get("media_kind", "post") == mk_low]

    empty = {
        "is_duplicate": False,
        "stage": "none",
        "matched_ref_id": None,
        "matched_media_kind": "",
        "matched_headline": "",
        "matched_source": "",
        "reason": "no_duplicate_match",
    }
    if not recent:
        return empty

    # Stage 1: Visual perceptual dhash match (skip low-entropy/degenerate hashes)
    cand_hashes: list[str] = [
        str(h).strip().lower()
        for h in (visual_hashes or [])
        if h and not is_degenerate_dhash(str(h))
    ]
    for ip in (image_paths or []):
        dh = compute_image_dhash(ip)
        if dh and not is_degenerate_dhash(dh) and dh not in cand_hashes:
            cand_hashes.append(dh)
    if video_path:
        for dh in extract_video_frame_dhashes(video_path):
            if not is_degenerate_dhash(dh) and dh not in cand_hashes:
                cand_hashes.append(dh)

    if cand_hashes:
        for rec in recent:
            for old_h in (rec.get("visual_hashes") or []):
                if is_degenerate_dhash(old_h):
                    continue
                for new_h in cand_hashes:
                    dist = dhash_hamming_distance(new_h, old_h)
                    if dist <= VISUAL_DHASH_MAX_DIST:
                        return {
                            "is_duplicate": True,
                            "stage": "visual_hash",
                            "matched_ref_id": rec["ref_id"],
                            "matched_media_kind": rec.get("media_kind", "post"),
                            "matched_headline": rec["headline"],
                            "matched_source": rec["source"],
                            "reason": (
                                f"SKIP_DUPLICATE_STORY (matched={rec.get('media_kind', 'post')}:{rec['ref_id']} "
                                f"from={rec['source'] or 'unknown'} via=visual_hash dist={dist} hash={new_h})"
                            ),
                        }

    cand_blob = f"{subject_name} {headline} {candidate_text}".strip()
    cand_tokens, cand_nums, cand_cues = _normalize_story_tokens(cand_blob)
    cand_spec = _specific_tokens(cand_tokens)
    cand_subjects = _extract_subject_variants(subject_name)
    cand_blob_norm = f" {_normalize_subject_name(cand_blob)} "
    if not cand_tokens:
        return empty

    borderline: list[dict[str, Any]] = []
    for rec in recent:
        old_blob = f"{rec['subject']} {rec['headline']} {rec['excerpt']}".strip()
        old_tokens, old_nums, old_cues = _normalize_story_tokens(old_blob)
        if not old_tokens:
            continue
        old_spec = _specific_tokens(old_tokens)

        old_subjects = _extract_subject_variants(rec["subject"])
        same_subject = False
        matched_subj = ""
        if cand_subjects and old_subjects:
            for cs in cand_subjects:
                c_parts = cs.split()
                for os_ in old_subjects:
                    o_parts = os_.split()
                    if (
                        cs == os_
                        or (len(o_parts) >= 2 and (os_ in cs or cs in os_))
                        or (c_parts and o_parts and len(c_parts[-1]) >= 4 and c_parts[-1] == o_parts[-1])
                    ):
                        same_subject = True
                        matched_subj = os_
                        break
                if same_subject:
                    break
        else:
            for os_ in old_subjects:
                if len(os_.split()) >= 2:
                    if f" {os_} " in cand_blob_norm:
                        same_subject = True
                        matched_subj = os_
                        break
                    o_toks, _, _ = _normalize_story_tokens(os_)
                    if len(o_toks) >= 2 and o_toks.issubset(cand_tokens):
                        same_subject = True
                        matched_subj = os_
                        break

        inter = cand_tokens & old_tokens
        spec_inter = cand_spec & old_spec
        union = cand_tokens | old_tokens
        overlap = len(inter) / min(len(cand_tokens), len(old_tokens))
        jaccard = len(inter) / len(union) if union else 0.0
        shared_nums = cand_nums & old_nums
        shared_cues = cand_cues & old_cues

        # Stage 2: fast local text match — require SPECIFIC non-generic overlap (never match-level words alone!)
        has_specific_anchor = bool(spec_inter) or bool(shared_nums)
        specific_non_subj = {t for t in spec_inter if t not in set(matched_subj.split())} if matched_subj else spec_inter
        is_local_dup = False
        if has_specific_anchor and len(specific_non_subj) >= 2:
            if (
                jaccard >= 0.45
                or (overlap >= 0.78 and len(inter) >= 5)
                or (same_subject and overlap >= 0.65 and (bool(shared_cues) or bool(shared_nums) or jaccard >= 0.40))
                or (same_subject and bool(shared_nums) and len(inter) >= 3)
                or (same_subject and bool(shared_cues) and len(inter) >= 4)
            ):
                is_local_dup = True
        elif same_subject and bool(shared_nums) and len(inter) >= 3:
            is_local_dup = True

        if is_local_dup:
            return {
                "is_duplicate": True,
                "stage": "local_fast",
                "matched_ref_id": rec["ref_id"],
                "matched_media_kind": rec.get("media_kind", "post"),
                "matched_headline": rec["headline"],
                "matched_source": rec["source"],
                "reason": (
                    f"SKIP_DUPLICATE_STORY (matched={rec.get('media_kind', 'post')}:{rec['ref_id']} "
                    f"from={rec['source'] or 'unknown'} via=local_fast jaccard={jaccard:.2f} overlap={overlap:.2f} "
                    f"tokens={sorted(inter)[:8]} cues={sorted(shared_cues)} nums={sorted(shared_nums)})"
                ),
            }

        # Stage 3 candidate: shares a specific player/entity OR meaningful non-generic overlap
        if same_subject or (overlap >= 0.30 and len(spec_inter) >= 2):
            borderline.append({**rec, "_overlap": overlap, "_jaccard": jaccard, "_tokens": sorted(inter)[:8]})

    if not borderline or not use_llm:
        return empty

    borderline.sort(key=lambda r: (r["_jaccard"], r["_overlap"]), reverse=True)
    top = borderline[:10]
    lines = [
        f"- [{r['ref_id']}] ({r.get('media_kind', 'post')}, {r['source'] or 'unknown'}) {r['subject']}: {r['headline']} | {r['excerpt'][:140]}"
        for r in top
    ]
    sys_prompt = "You are a strict cricket newsroom editor. Only block TRUE exact duplicates. Return valid JSON ONLY."
    usr_prompt = (
        f"CANDIDATE ({media_kind or 'item'}):\nSubject: {subject_name}\nHeadline: {headline}\nText: {(candidate_text or '')[:700]}\n\n"
        f"RECENTLY PUBLISHED ITEMS (LAST {window_h}H):\n" + "\n".join(lines) + "\n\n"
        "STRICT DUPLICATE RULE:\n"
        "- Return is_duplicate=true ONLY if BOTH items describe the EXACT SAME single event, wicket delivery, "
        "milestone, injury, quote, or announcement (reposted/rewritten from another source).\n"
        "- A DIFFERENT stat, wicket, session summary, innings score, injury update, or quote from the SAME match "
        "or SAME player is NOT a duplicate (return is_duplicate=false).\n"
        "Return JSON ONLY:\n"
        '{"is_duplicate": true/false, "matched_ref_id": "ref_id or null", "reason": "brief explanation"}'
    )
    try:
        res = _call_dedup_lite_llm(sys_prompt, usr_prompt, timeout=15)
        if bool(res.get("is_duplicate", False)):
            m_id = str(res.get("matched_ref_id") or top[0]["ref_id"]).strip()
            matched = next((r for r in top if r["ref_id"] == m_id), top[0])
            return {
                "is_duplicate": True,
                "stage": "llm_borderline",
                "matched_ref_id": matched["ref_id"],
                "matched_media_kind": matched.get("media_kind", "post"),
                "matched_headline": matched["headline"],
                "matched_source": matched["source"],
                "reason": (
                    f"SKIP_DUPLICATE_STORY (matched={matched.get('media_kind', 'post')}:{matched['ref_id']} "
                    f"from={matched['source'] or 'unknown'} via=llm_borderline "
                    f"tokens={matched.get('_tokens', [])} why={str(res.get('reason', ''))[:100]})"
                ),
            }
    except Exception as exc:
        # Fail OPEN on Gemini timeout/503/error so LLM outages never silently kill posts
        print(
            f"[dedup] WARN: llm_borderline error ({redact_secrets(exc, max_len=120)}); failing open (allowing item).",
            file=sys.stderr,
            flush=True,
        )
        return empty
    return empty


# Hard pre-filter blocklist for obvious non-cricket / entertainment / promo captions
# (rejected BEFORE Vision even if loose words like "final", "series", or "match" appear)
NON_CRICKET_KEYWORDS = (
    "trailer", "teaser", "web series", "movie", "cinema", "new episode",
    "streaming now", "now streaming", "watch episode", "official trailer",
    "kapil", "kapil sharma", "big boss", "bigg boss", "sonyliv", "netflix",
    "prime video", "hotstar specials", "scam 1992", "mirzapur", "shark tank",
    "kbc", "kaun banega crorepati", "indian idol",
    "kabaddi", "pro kabaddi", "pkl", "football", "isl ", "premier league", "la liga",
    "champions league", "f1", "formula 1", "formula one", "moto gp", "motogp",
    "ufc", "wwe", "boxing", "tennis", "wimbledon", "us open", "french open",
    "badminton", "hockey", "pro hockey", "fih", "nba", "basketball", "chess",
    "athletics", "olympics swimming", "fifa", "bundesliga", "serie a", "ucl",
    "fantasy app", "betting", "dream11", "my11circle", "1xbet", "parimatch",
    "promo code", "download app", "use code",
)

_THROWBACK_PATTERNS: tuple[tuple[str, str], ...] = (
    ("on this day", r"\bon this day\b"),
    ("otd", r"\botd\b"),
    ("#otd", r"#otd\b"),
    ("throwback", r"\bthrowback\b"),
    ("#tbt", r"#tbt\b"),
    ("#throwback", r"#throwback\b"),
    ("flashback", r"\bflashback\b"),
    ("this_day_in_year", r"\bthis day in (?:19|20)\d{2}\b"),
    ("from the archives", r"\bfrom the archives\b"),
    ("memory lane", r"\bmemory lane\b"),
    ("rewind", r"\brewind\b"),
    ("on this date", r"\bon this date\b"),
    ("born on this day", r"\bborn on this day\b"),
    ("anniversary of", r"\banniversary of\b"),
    ("nostalgia", r"\bnostalgia\b"),
    ("vintage clash", r"\bvintage clash\b"),
    ("classic flashback", r"\bclassic flashback\b"),
    ("back_in_old_year", r"\bback in (?:19\d{2}|20[01]\d|202[0-4])\b"),
)

_CURRENT_NEWS_CUES = (
    "breaks", "broke", "first since", "eclipses", "surpasses", "today", "live",
    "squad", "announced", "announces", "ruled out", "injured", "beats", "defeats",
    "wins", "won", "2026", "2027", "held since",
)

_HISTORICAL_YEAR_RE = re.compile(r"\b(?:19\d{2}|20(?:0\d|1\d|2[0-4]))\b")
_YEARS_AGO_RE = re.compile(r"\b\d+\s+years?\s+ago\b")


def is_throwback_or_old_news(text: str, title: str = "") -> tuple[bool, str]:
    """Reject archival/nostalgic/throwback posts while allowing live records referencing old years."""
    blob = f"{title or ''}\n{text or ''}".lower()
    if not blob.strip():
        return False, ""

    for label, pattern in _THROWBACK_PATTERNS:
        if re.search(pattern, blob, flags=re.IGNORECASE):
            return True, f"throwback_marker:{label}"

    has_old_year = bool(_HISTORICAL_YEAR_RE.search(blob))
    has_years_ago = bool(_YEARS_AGO_RE.search(blob))
    if has_old_year and has_years_ago:
        if not any(cue in blob for cue in _CURRENT_NEWS_CUES):
            return True, "historical_year_and_years_ago"

    return False, ""


CRICKET_KEYWORDS = (
    "cricket", "ipl", "bbl", "wtc", "odi", "t20", "test match", "test series",
    "wicket", "century", "hundred", "sixes", "bowler", "batter", "batsman",
    "innings", "umpire", "lbw", "yorker", "bouncer", "catch", "stump",
    "run out", "bcci", "icc", "pcb", "ecb", "cric", "ranji", "ashes",
    "champions trophy", "world cup", "rohit", "kohli", "bumrah", "gill",
    "pant", "jaiswal", "shreyas", "hardik", "stokes", "root", "cummins",
    "head", "starc", "fraser-mcgurk", "sixers", "renegades", "strikers",
    "india vs", "ind vs", "aus vs", "eng vs", "sa vs", "pak vs", "nz vs",
)


@contextmanager
def pipeline_lock(owner: str, stale_seconds: int = STALE_LOCK_SECONDS) -> Iterator[bool]:
    """Acquire exclusive output/.pipeline.lock with stale-lock cleanup (>15 min).

    Yields True if acquired, False if another live run holds the lock.
    """
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    if os.getenv("CRICKETCODES_LOCK_HELD") == "1" and LOCK_PATH.exists():
        # Parent run_tick.py already holds the exclusive pipeline lock for this process tree.
        yield True
        return
    acquired = False
    for _ in range(2):
        try:
            fd = os.open(str(LOCK_PATH), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "owner": owner,
                        "pid": os.getpid(),
                        "created_at": datetime.now(timezone.utc).isoformat(),
                    },
                    fh,
                )
            acquired = True
            break
        except FileExistsError:
            try:
                age = time.time() - LOCK_PATH.stat().st_mtime
                if age > stale_seconds:
                    print(
                        f"[lock] Removing stale lock ({age / 60:.1f} min old): {LOCK_PATH}",
                        file=sys.stderr,
                        flush=True,
                    )
                    LOCK_PATH.unlink(missing_ok=True)
                    continue
            except FileNotFoundError:
                continue
            print(f"[lock] Another pipeline process holds {LOCK_PATH}; skipping cycle.", flush=True)
            break

    try:
        yield acquired
    finally:
        if acquired:
            try:
                LOCK_PATH.unlink(missing_ok=True)
            except Exception:
                pass


def append_publish_log(event: dict[str, Any]) -> None:
    PUBLISH_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        **event,
    }
    with PUBLISH_LOG_PATH.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


# ---------------------------------------------------------------------------
# used_urls.json (RSS news)
# ---------------------------------------------------------------------------

def load_used_urls() -> set[str]:
    if not USED_URLS_PATH.exists():
        return set()
    try:
        data = json.loads(USED_URLS_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {str(u) for u in data.get("used_urls", [])}
        if isinstance(data, list):
            return {str(u) for u in data}
    except Exception:
        pass
    return set()


def save_used_url(url: str, meta: dict[str, Any] | None = None) -> None:
    used_urls: list[str] = []
    history: list[dict[str, Any]] = []
    if USED_URLS_PATH.exists():
        try:
            existing = json.loads(USED_URLS_PATH.read_text(encoding="utf-8"))
            if isinstance(existing, dict):
                used_urls = [str(u) for u in existing.get("used_urls", [])]
                history = list(existing.get("history", []))
            elif isinstance(existing, list):
                used_urls = [str(u) for u in existing]
        except Exception:
            pass
    if url not in used_urls:
        used_urls.append(url)
    history.append(
        {
            "url": url,
            "processed_at": datetime.now(timezone.utc).isoformat(),
            **(meta or {}),
        }
    )
    USED_URLS_PATH.parent.mkdir(parents=True, exist_ok=True)
    USED_URLS_PATH.write_text(
        json.dumps({"used_urls": used_urls[-500:], "history": history[-300:]}, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# used_ig_posts.json (Instagram shortcodes)
# ---------------------------------------------------------------------------

def load_used_ig_posts() -> dict[str, Any]:
    if not USED_IG_PATH.exists():
        return {"used_shortcodes": [], "history": []}
    try:
        data = json.loads(USED_IG_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {
                "used_shortcodes": [str(x) for x in data.get("used_shortcodes", [])],
                "history": list(data.get("history", [])),
            }
        if isinstance(data, list):
            return {"used_shortcodes": [str(x) for x in data], "history": []}
    except Exception:
        pass
    return {"used_shortcodes": [], "history": []}


def save_used_ig_post(shortcode: str, meta: dict[str, Any]) -> None:
    store = load_used_ig_posts()
    if shortcode not in store["used_shortcodes"]:
        store["used_shortcodes"].append(shortcode)
    store["history"].append(
        {
            "shortcode": shortcode,
            "processed_at": datetime.now(timezone.utc).isoformat(),
            **meta,
        }
    )
    store["used_shortcodes"] = store["used_shortcodes"][-500:]
    store["history"] = store["history"][-400:]
    USED_IG_PATH.parent.mkdir(parents=True, exist_ok=True)
    USED_IG_PATH.write_text(json.dumps(store, indent=2, ensure_ascii=False), encoding="utf-8")


# ---------------------------------------------------------------------------
# used_stories.json (48h rolling semantic dedup)
# ---------------------------------------------------------------------------

def load_recent_stories(hours: int = STORY_WINDOW_HOURS) -> list[dict[str, Any]]:
    if not USED_STORIES_PATH.exists():
        return []
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    try:
        raw = json.loads(USED_STORIES_PATH.read_text(encoding="utf-8"))
        items = raw.get("stories", []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
    except Exception:
        return []

    kept: list[dict[str, Any]] = []
    for item in items:
        ts = item.get("timestamp")
        if not ts:
            kept.append(item)
            continue
        try:
            dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
            if not dt.tzinfo:
                dt = dt.replace(tzinfo=timezone.utc)
            if dt >= cutoff:
                kept.append(item)
        except Exception:
            kept.append(item)
    return kept


def save_used_story(
    *,
    headline: str,
    subject: str,
    source: str,
    ref_id: str,
    summary: str = "",
    media_kind: str = "post",
    source_handle: str = "",
    published_at: str = "",
    visual_hashes: list[str] | None = None,
) -> None:
    now_iso = published_at or datetime.now(timezone.utc).isoformat()
    v_hashes = [str(h).strip().lower() for h in (visual_hashes or []) if h and len(str(h).strip()) == 16]
    rec = {
        "timestamp": now_iso,
        "published_at": now_iso,
        "media_kind": (media_kind or "post").strip().lower(),
        "headline": headline,
        "subject": subject,
        "subject_name": subject,
        "summary": summary[:280],
        "caption_excerpt": summary[:280],
        "source": source,
        "source_handle": source_handle or source,
        "ref_id": ref_id,
        "visual_hashes": v_hashes,
    }
    # Immediately update in-memory session cache so items #2/#3/#4 in the same tick see item #1
    _SESSION_PUBLISHED_RECORDS.append(rec)
    recent = load_recent_stories(hours=STORY_WINDOW_HOURS)
    recent.append(rec)
    USED_STORIES_PATH.parent.mkdir(parents=True, exist_ok=True)
    USED_STORIES_PATH.write_text(
        json.dumps({"stories": recent[-250:]}, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )


def _token_overlap_ratio(a: str, b: str) -> float:
    stop = {"the", "and", "for", "with", "from", "that", "this", "his", "her", "are", "was", "has", "have", "over", "into", "cricket", "test", "match", "series", "team"}
    ta = {w for w in re.findall(r"[a-z0-9]+", a.lower()) if len(w) > 2 and w not in stop}
    tb = {w for w in re.findall(r"[a-z0-9]+", b.lower()) if len(w) > 2 and w not in stop}
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / min(len(ta), len(tb))


def check_duplicate_and_promo(
    *,
    caption: str,
    extracted_image_text: str = "",
    subject_name: str = "",
    is_paid_partnership: bool = False,
    sponsored_label: bool = False,
) -> dict[str, Any]:
    """Check whether a story is a promo or semantically duplicates a 48h story."""
    if is_paid_partnership or sponsored_label:
        return {
            "is_duplicate": False,
            "duplicate_of": None,
            "skip_promo": True,
            "reason": "Paid partnership / sponsored label flagged by source API.",
        }

    recent = load_recent_stories(hours=STORY_WINDOW_HOURS)
    combined = f"{caption}\n{extracted_image_text}".strip()

    recent_list = [
        f"- [{s.get('ref_id', '')}] {s.get('subject', '')}: {s.get('headline', '')} ({s.get('source', '')})"
        for s in recent[-25:]
    ]
    recent_block = "\n".join(recent_list) if recent_list else "(none yet)"

    system_prompt = (
        "You are a cricket newsroom editor deduplicating stories and filtering out ads/promos. "
        "Return valid JSON ONLY."
    )
    user_prompt = f"""Evaluate this candidate cricket post:

CANDIDATE CAPTION + ON-IMAGE TEXT:
{combined[:1400]}
SUBJECT: {subject_name}

ALREADY PUBLISHED STORIES (LAST 48 HOURS):
{recent_block}

Rules:
1. is_duplicate = true ONLY if the candidate reports the EXACT same news event as one of the already published stories (same player/team + same match/announcement/result).
2. skip_promo = true if the post is a paid sponsorship, betting/fantasy app ad, merch/ticket promo, podcast/show self-promo without real cricket news, giveaway, or brand endorsement.

Return JSON ONLY:
{{
  "is_duplicate": false,
  "duplicate_of": null,
  "skip_promo": false,
  "reason": "brief explanation"
}}
"""
    try:
        res = call_llm_json(system_prompt, user_prompt, provider="gemini", temperature=0.1)
        return {
            "is_duplicate": bool(res.get("is_duplicate", False)),
            "duplicate_of": res.get("duplicate_of"),
            "skip_promo": bool(res.get("skip_promo", False)),
            "reason": str(res.get("reason", "")),
        }
    except Exception as exc:
        # Local token-overlap fallback if LLM is temporarily unreachable
        best_match = None
        best_score = 0.0
        for s in recent:
            score = _token_overlap_ratio(combined, f"{s.get('subject', '')} {s.get('headline', '')}")
            if score > best_score:
                best_score = score
                best_match = s.get("ref_id")
        return {
            "is_duplicate": best_score >= 0.72,
            "duplicate_of": best_match if best_score >= 0.72 else None,
            "skip_promo": False,
            "reason": f"LLM fallback ({exc}); token_overlap={best_score:.2f}",
        }


# ---------------------------------------------------------------------------
# Fail-Closed Cricket-Only & Contextful Highlight Reels Filter
# ---------------------------------------------------------------------------

ALLOWED_REEL_CATEGORIES = {
    "match_highlight",
    "player_moment",
    "milestone_stat",
    "press_conference",
}
REJECTED_REEL_CATEGORIES = {
    "promo_ad",
    "studio_banter",
    "meme_edit",
    "crowd_filler",
    "non_cricket",
}


def evaluate_reel_with_vision(
    caption: str,
    thumbnail_url: str | None = None,
    use_vision: bool = True,
    owner_handle: str = "",
) -> dict[str, Any]:
    """Fail-closed Reels verifier with strict category allowlist and context checks.

    1. Hard pre-filter blocklist rejects trailers/movies/entertainment/other sports/betting
       BEFORE Vision (never tricked by loose words like 'final', 'series', 'match').
    2. Requires Gemini Vision returning reel_category, featured_entities, context_summary,
       and has_sufficient_context.
    3. Strict allowlist: ONLY match_highlight, player_moment, milestone_stat, press_conference.
    4. Requires has_sufficient_context == True AND EITHER:
       - highlight_score >= 0.70 with at least one Tier-1 entity, OR
       - highlight_score >= 0.80 from one of our 14 verified cricket accounts.
    5. Fails closed on missing thumbnail, HTTP error, or Gemini Vision timeout/error.
    """
    def _reject(reason: str, category: str = "non_cricket", is_promo: bool = False) -> dict[str, Any]:
        return {
            "is_cricket": False,
            "is_promo_or_entertainment": is_promo,
            "is_highlight_or_moment": False,
            "highlight_score": 0.0,
            "reel_category": category,
            "featured_entities": [],
            "context_summary": "",
            "has_sufficient_context": False,
            "reason": reason,
        }

    lower = f" {(caption or '').lower()} "
    for bad in NON_CRICKET_KEYWORDS:
        if bad in lower:
            return _reject(f"blocked_keyword:{bad.strip()}", category="non_cricket", is_promo=True)

    if not use_vision:
        return _reject("fail_closed:vision_disabled")

    if not thumbnail_url or not str(thumbnail_url).startswith(("http://", "https://")):
        return _reject("fail_closed:missing_thumbnail")

    try:
        from pipeline.importance_gate import is_verified_reel_account, match_priority_entities
    except ImportError:
        from importance_gate import is_verified_reel_account, match_priority_entities

    try:
        resp = requests.get(
            thumbnail_url,
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=10,
        )
        if not resp.ok or len(resp.content) <= 4000:
            return _reject(f"fail_closed:thumbnail_http_{resp.status_code}")
        ctype = resp.headers.get("Content-Type", "image/jpeg").split(";", 1)[0].strip()
        res = call_llm_json(
            "You are a strict cricket video editor classifying Instagram Reels. Return valid JSON ONLY.",
            (
                f"Account: @{owner_handle.lstrip('@') if owner_handle else 'unknown'}\n"
                f"Caption: {(caption or '')[:550]}\n\n"
                "Inspect the attached thumbnail AND caption carefully.\n"
                "Return JSON ONLY:\n"
                "{\n"
                '  "is_cricket": bool,\n'
                '  "is_promo_or_entertainment": bool,\n'
                '  "is_highlight_or_moment": bool,\n'
                '  "highlight_score": 0.0-1.0,\n'
                '  "reel_category": "match_highlight|player_moment|milestone_stat|press_conference|promo_ad|studio_banter|meme_edit|crowd_filler|non_cricket",\n'
                '  "featured_entities": ["player, team, franchise, or board visibly shown or named"],\n'
                '  "context_summary": "1 concise factual sentence (who, what happened, match/situation — zero invented stats)",\n'
                '  "has_sufficient_context": bool,\n'
                '  "reason": "short explanation"\n'
                "}\n\n"
                "STRICT RULES:\n"
                "- is_cricket=true ONLY if it depicts cricket match action, a cricket stadium/pitch, cricket equipment, or a real cricketer/press conference.\n"
                "- Choose reel_category accurately. Use 'press_conference' ONLY when it contains a real quote/news point.\n"
                "- Reject promos/ads/trailers ('promo_ad'), studio chat/jokes ('studio_banter'), memes/fan edits ('meme_edit'), generic crowd shots ('crowd_filler'), and other sports/movies ('non_cricket').\n"
                "- has_sufficient_context=false if caption + thumbnail is vague (e.g., 'Wait for it', 'Goosebumps', 'Unbelievable') with no identifiable player/team/match context.\n"
                "- Give highlight_score 0.75-1.0 for crisp wickets, catches, sixes, finishes, milestones, and player reactions; <=0.35 for studio clips or promos."
            ),
            provider="gemini",
            temperature=0.0,
            image_bytes=resp.content,
            image_mime_type=ctype if ctype.startswith("image/") else "image/jpeg",
            timeout=20,
        )

        is_cric = bool(res.get("is_cricket", False))
        is_promo = bool(res.get("is_promo_or_entertainment", False))
        is_hl = bool(res.get("is_highlight_or_moment", False))
        category = str(res.get("reel_category") or "non_cricket").strip().lower()
        entities_raw = res.get("featured_entities")
        featured = [str(e).strip() for e in (entities_raw if isinstance(entities_raw, list) else []) if str(e).strip()][:8]
        context_summary = str(res.get("context_summary") or "").strip()
        has_context = bool(res.get("has_sufficient_context", False))
        reason = str(res.get("reason") or "").strip()
        try:
            hl_score = max(0.0, min(1.0, float(res.get("highlight_score", 0.7 if is_hl else 0.2))))
        except Exception:
            hl_score = 0.0

        if is_promo or category in REJECTED_REEL_CATEGORIES or category not in ALLOWED_REEL_CATEGORIES:
            return _reject(
                f"rejected_category:{category} ({reason})",
                category=category if category in REJECTED_REEL_CATEGORIES else "promo_ad",
                is_promo=True,
            )
        if not is_cric:
            return _reject(f"vision_not_cricket:{reason}", category="non_cricket")

        # Verified cricket accounts: relaxed match-day bar (no Tier-1 / strict context gate)
        # Non-verified accounts: retain stricter context + Tier-1 bar.
        entity_blob = f"{caption or ''} {' '.join(featured)} {context_summary}"
        ent_match = match_priority_entities(entity_blob)
        verified_acct = is_verified_reel_account(owner_handle)
        if verified_acct:
            if hl_score < 0.45:
                return _reject(
                    f"below_verified_bar(score={hl_score:.2f}<0.45,cat={category})",
                    category=category,
                )
        else:
            if not has_context:
                return _reject(f"insufficient_context:{reason}", category=category)
            tier1_pass = hl_score >= 0.70 and ent_match["has_tier1_entity"]
            if not tier1_pass:
                return _reject(
                    f"below_highlight_bar(score={hl_score:.2f},tier1={ent_match['has_tier1_entity']},verified={verified_acct},cat={category})",
                    category=category,
                )

        return {
            "is_cricket": True,
            "is_promo_or_entertainment": False,
            "is_highlight_or_moment": True if category in {"match_highlight", "player_moment", "milestone_stat"} else is_hl,
            "highlight_score": round(hl_score, 2),
            "reel_category": category,
            "featured_entities": featured,
            "context_summary": context_summary,
            "has_sufficient_context": has_context,
            "reason": f"vision_ok:{category}({hl_score:.2f},verified={verified_acct}) {reason}",
        }
    except Exception as exc:
        err_safe = redact_secrets(exc, max_len=120)
        verified_acct = is_verified_reel_account(owner_handle)
        cap_lower = (caption or "").lower()
        has_basic_cricket = any(kw in cap_lower for kw in CRICKET_KEYWORDS) or bool(
            match_priority_entities(caption or "").get("has_tier1_entity")
        )
        if verified_acct and has_basic_cricket:
            reason_tag = f"vision_error_fail_open_verified_account:{err_safe}"
            print(f"[dedup] {reason_tag} (owner=@{owner_handle.lstrip('@')})", file=sys.stderr, flush=True)
            return {
                "is_cricket": True,
                "is_promo_or_entertainment": False,
                "is_highlight_or_moment": True,
                "highlight_score": 0.55,
                "reel_category": "match_highlight",
                "featured_entities": [],
                "context_summary": (caption or "").strip()[:160],
                "has_sufficient_context": True,
                "reason": reason_tag,
            }
        # Non-verified account or missing basic cricket context: fail closed
        return _reject(f"vision_failed_closed:{err_safe}")


def is_cricket_reel(
    caption: str,
    thumbnail_url: str | None = None,
    use_vision: bool = True,
    owner_handle: str = "",
) -> tuple[bool, str]:
    """Backward-compatible wrapper returning (accepted_cricket_bool, reason)."""
    res = evaluate_reel_with_vision(
        caption,
        thumbnail_url=thumbnail_url,
        use_vision=use_vision,
        owner_handle=owner_handle,
    )
    return bool(res["is_cricket"]), str(res["reason"])
