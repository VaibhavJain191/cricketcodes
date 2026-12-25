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
STORY_WINDOW_HOURS = 48

try:
    from pipeline.llm_client import call_llm_json
except ImportError:
    from llm_client import call_llm_json

# Fast keyword pre-filter for obvious non-cricket posts on multi-sport broadcaster pages
NON_CRICKET_KEYWORDS = (
    "kabaddi", "pro kabaddi", "pkl", "football", "isl ", "premier league", "la liga",
    "champions league", "f1", "formula 1", "formula one", "moto gp", "motogp",
    "ufc", "wwe", "boxing", "tennis", "wimbledon", "us open", "french open",
    "badminton", "hockey", "pro hockey", "fih", "nba", "basketball", "chess",
    "athletics", "olympics swimming", "fifa", "bundesliga", "serie a", "ucl",
    "biggboss", "bigg boss", "web series", "movie trailer", "new movie",
    "streaming now on sonyliv", "scam 1992", "mirzapur", "shark tank", "kbc",
    "kaun banega crorepati", "indian idol", "kapil sharma",
)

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
) -> None:
    recent = load_recent_stories(hours=STORY_WINDOW_HOURS)
    recent.append(
        {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "headline": headline,
            "subject": subject,
            "summary": summary[:280],
            "source": source,
            "ref_id": ref_id,
        }
    )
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
# Cricket-Only Filter for Broadcaster Reels (keyword reject + Vision check)
# ---------------------------------------------------------------------------

def is_cricket_reel(
    caption: str,
    thumbnail_url: str | None = None,
    use_vision: bool = True,
) -> tuple[bool, str]:
    """Fast non-cricket keyword reject followed by optional Gemini Vision thumbnail check."""
    lower = (caption or "").lower()
    has_cricket_kw = any(k in lower for k in CRICKET_KEYWORDS)
    has_non_cricket_kw = any(k in lower for k in NON_CRICKET_KEYWORDS)

    if has_non_cricket_kw and not has_cricket_kw:
        return False, "matched non-cricket keyword without cricket terms"

    if has_cricket_kw and not has_non_cricket_kw:
        return True, "matched cricket keyword"

    if use_vision and thumbnail_url and thumbnail_url.startswith("http"):
        try:
            resp = requests.get(
                thumbnail_url,
                headers={"User-Agent": "Mozilla/5.0"},
                timeout=10,
            )
            if resp.ok and len(resp.content) > 4000:
                ctype = resp.headers.get("Content-Type", "image/jpeg").split(";", 1)[0].strip()
                res = call_llm_json(
                    "You classify social media video thumbnails. Return valid JSON ONLY.",
                    (
                        f"Caption: {caption[:400]}\n\n"
                        "Is this Instagram Reel specifically about CRICKET (players, match action, "
                        "commentary, press conference, cricket analysis) — NOT football, kabaddi, "
                        "tennis, movies, entertainment, or other sports?\n"
                        'Return JSON ONLY: {"is_cricket": true/false, "reason": "short"}'
                    ),
                    provider="gemini",
                    temperature=0.0,
                    image_bytes=resp.content,
                    image_mime_type=ctype if ctype.startswith("image/") else "image/jpeg",
                )
                return bool(res.get("is_cricket", False)), f"vision: {res.get('reason', '')}"
        except Exception as exc:
            return has_cricket_kw, f"vision unavailable ({exc}); cricket_kw={has_cricket_kw}"

    return has_cricket_kw, "keyword fallback (no thumbnail/vision)"
