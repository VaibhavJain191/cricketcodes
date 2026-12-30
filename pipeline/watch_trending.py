"""Trending player & hashtag discovery lane for @cricketcodes.

Sources:
  1. Instagram hashtags (config/trending_targets.json -> ig_hashtags) via existing
     pipeline/ig_providers.py helpers + provider tokens, with graceful skip/failover
     when a provider lacks hashtag support.
  2. X / Twitter trends (config/trending_targets.json -> x_queries / player_watch)
     via Serper.dev /search (tbs="qdr:d") when SERPER_API_KEY is set.

Quality, Dedup & Safety:
  - Fast spam pre-filter (birthday wishes, throwbacks, fan edits, betting/promo spam).
  - Strict Gemini quality gate (actual recent cricket news, stat, quote, or match moment).
  - Shared dedup against output/used_urls.json and output/used_ig_posts.json.
  - Same-player / same-story cooldown via check_subject_story_cooldown() (1/player/6h,
    skip overlapping stories within 12h).
  - Routes approved items through make_post.py + publish_ig.py so they inherit
    match-photo priority, output/used_photos.json, face_box framing, and gender/league checks.
  - Hard-capped at --max-items 1 per run by default.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests
from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT_DIR / "config" / "trending_targets.json"
OUTPUT_DIR = ROOT_DIR / "output"
POSTS_DIR = OUTPUT_DIR / "posts"

load_dotenv(ROOT_DIR / ".env")

try:
    from pipeline.dedup import (
        append_publish_log,
        compute_image_dhash,
        is_duplicate_story,
        is_throwback_or_old_news,
        is_within_max_age,
        load_used_ig_posts,
        load_used_urls,
        pipeline_lock,
        save_used_ig_post,
        save_used_story,
        save_used_url,
    )
    from pipeline.ig_providers import (
        CAP_ENSEMBLEDATA_DAILY_UNITS,
        ProviderQuotaError,
        ProviderUnavailableError,
        _extract_list,
        _filter_and_sort_items,
        _request_with_retry_after,
        get_provider_usage,
        normalize_item,
        record_usage,
    )
    from pipeline.llm_client import call_llm_json
    from pipeline.make_post import check_subject_story_cooldown, format_source_credit, record_used_photo
    from pipeline.importance_gate import check_daily_publish_caps, score_post_importance
    from pipeline.notify_telegram import DEFAULT_PROFILE_URL, send_telegram_teaser
    from pipeline.publish_ig import get_quota_status
    from pipeline.security import redact_secrets
except ImportError:
    from dedup import (
        append_publish_log,
        compute_image_dhash,
        is_duplicate_story,
        is_throwback_or_old_news,
        is_within_max_age,
        load_used_ig_posts,
        load_used_urls,
        pipeline_lock,
        save_used_ig_post,
        save_used_story,
        save_used_url,
    )
    from ig_providers import (
        CAP_ENSEMBLEDATA_DAILY_UNITS,
        ProviderQuotaError,
        ProviderUnavailableError,
        _extract_list,
        _filter_and_sort_items,
        _request_with_retry_after,
        get_provider_usage,
        normalize_item,
        record_usage,
    )
    from llm_client import call_llm_json
    from make_post import check_subject_story_cooldown, format_source_credit, record_used_photo
    from importance_gate import check_daily_publish_caps, score_post_importance
    from notify_telegram import DEFAULT_PROFILE_URL, send_telegram_teaser
    from publish_ig import get_quota_status
    from security import redact_secrets

IST_TZ = timezone(timedelta(hours=5, minutes=30))
PHOTO_SOURCE_RE = re.compile(r"PHOTO_SOURCE=([a-z0-9_-]+)")
SKIP_REASON_RE = re.compile(r"SKIP_REASON=([a-z0-9_-]+)")
POST_META_RE = re.compile(r"POST_META_JSON=(\{.*\})")
MEDIA_ID_RE = re.compile(r"PUBLISHED media_id=([A-Za-z0-9_-]+)")
PERMALINK_RE = re.compile(r"PERMALINK=(https?://\S+)")

OBVIOUS_SPAM_PATTERNS = (
    "happy birthday",
    "hbd ",
    "many more happy returns",
    "throwback",
    "#tbt",
    "#flashback",
    "on this day",
    "years ago today",
    "fan edit",
    "editz",
    "status video",
    "whatsapp status",
    "wallpaper",
    "giveaway",
    "link in bio",
    "follow for more",
    "promo code",
    "betting",
    "dream11",
    "my11circle",
    "1xbet",
    "parimatch",
    "stake.com",
    "fantasy team",
    "paid promotion",
    "use code",
    "dm for collab",
    "dm for promo",
)


def load_trending_targets() -> dict[str, list[str]]:
    if not CONFIG_PATH.exists():
        return {"ig_hashtags": [], "player_watch": [], "x_queries": []}
    data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    return {
        "ig_hashtags": [str(h).lstrip("#").strip() for h in (data.get("ig_hashtags") or []) if str(h).strip()],
        "player_watch": [str(p).strip() for p in (data.get("player_watch") or []) if str(p).strip()],
        "x_queries": [str(q).strip() for q in (data.get("x_queries") or []) if str(q).strip()],
    }


def _parse_ts(raw: Any) -> datetime | None:
    if not raw:
        return None
    if isinstance(raw, (int, float)):
        v = float(raw)
        if v > 1e12:
            v /= 1000.0
        return datetime.fromtimestamp(v, tz=timezone.utc)
    s = str(raw).strip()
    if s.isdigit():
        v = float(s)
        if v > 1e12:
            v /= 1000.0
        return datetime.fromtimestamp(v, tz=timezone.utc)
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _is_obvious_spam(text: str) -> str | None:
    lower = f" {(text or '').lower()} "
    for pat in OBVIOUS_SPAM_PATTERNS:
        if pat in lower:
            return pat.strip()
    return None


# ---------------------------------------------------------------------------
# Source 1: Instagram Hashtags (reuses ig_providers helpers; graceful skip)
# ---------------------------------------------------------------------------

def _fetch_hashtag_apify(hashtags: list[str]) -> list[dict[str, Any]]:
    token = (os.getenv("APIFY_API_TOKEN") or "").strip()
    if not token:
        raise ProviderUnavailableError("APIFY_API_TOKEN not set")
    tags = hashtags[:4]
    resp = _request_with_retry_after(
        "POST",
        "https://api.apify.com/v2/acts/apify~instagram-hashtag-scraper/run-sync-get-dataset-items",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        json_body={"hashtags": tags, "resultsLimit": 5, "resultsType": "posts"},
        timeout=90,
        provider="apify_hashtag",
    )
    if resp.status_code in {400, 404, 501}:
        raise ProviderUnavailableError(f"apify_hashtag unsupported HTTP {resp.status_code}")
    if not resp.ok:
        raise ProviderUnavailableError(
            f"apify_hashtag HTTP {resp.status_code}: {redact_secrets(resp.text, max_len=180)}"
        )
    raw = _extract_list(resp.json()) if resp.text.strip() else []
    norm = [normalize_item("apify_hashtag", r) for r in raw]
    record_usage("apify_hashtag", items=len(norm), note=f"tags={','.join(tags)}")
    return _filter_and_sort_items(norm, skip_pinned=True)


def _fetch_hashtag_ensembledata(hashtags: list[str]) -> list[dict[str, Any]]:
    token = (os.getenv("ENSEMBLEDATA_API_KEY") or "").strip()
    if not token:
        raise ProviderUnavailableError("ENSEMBLEDATA_API_KEY not set")
    usage = get_provider_usage("ensembledata")
    if float(usage.get("daily_credits", 0.0)) >= CAP_ENSEMBLEDATA_DAILY_UNITS:
        raise ProviderQuotaError(
            f"ensembledata local daily cap reached ({usage.get('daily_credits')}/{CAP_ENSEMBLEDATA_DAILY_UNITS})"
        )
    out: list[dict[str, Any]] = []
    for tag in hashtags[:3]:
        try:
            resp = _request_with_retry_after(
                "GET",
                "https://ensembledata.com/apis/instagram/hashtag/posts",
                params={"name": tag, "cursor": "", "token": token},
                timeout=25,
                provider="ensembledata_hashtag",
            )
        except Exception as exc:
            raise ProviderUnavailableError(
                f"ensembledata_hashtag error for #{tag}: {redact_secrets(exc, max_len=180)}"
            ) from None
        if resp.status_code in {400, 404, 501}:
            raise ProviderUnavailableError(f"ensembledata_hashtag unsupported HTTP {resp.status_code}")
        if not resp.ok:
            raise ProviderUnavailableError(
                f"ensembledata_hashtag HTTP {resp.status_code}: {redact_secrets(resp.text, max_len=180)}"
            )
        data = resp.json()
        raw = _extract_list(data.get("data") if isinstance(data, dict) else data)
        units = float(data.get("units_charged") or max(1, len(raw))) if isinstance(data, dict) else 1.0
        out.extend(normalize_item("ensembledata_hashtag", r) for r in raw)
        record_usage("ensembledata", items=len(raw), credits=units, note=f"hashtag:{tag}")
    return _filter_and_sort_items(out, skip_pinned=True)


def _fetch_hashtag_socialapis(hashtags: list[str]) -> list[dict[str, Any]]:
    token = (os.getenv("SOCIALAPIS_API_KEY") or "").strip()
    if not token:
        raise ProviderUnavailableError("SOCIALAPIS_API_KEY not set")
    out: list[dict[str, Any]] = []
    for tag in hashtags[:3]:
        resp = _request_with_retry_after(
            "GET",
            "https://api.socialapis.io/instagram/hashtag/posts",
            headers={"x-api-token": token},
            params={"hashtag": tag},
            timeout=25,
            provider="socialapis_hashtag",
        )
        if resp.status_code in {400, 404, 501}:
            raise ProviderUnavailableError(f"socialapis_hashtag unsupported HTTP {resp.status_code}")
        if not resp.ok:
            raise ProviderUnavailableError(
                f"socialapis_hashtag HTTP {resp.status_code}: {redact_secrets(resp.text, max_len=180)}"
            )
        raw = _extract_list(resp.json())
        out.extend(normalize_item("socialapis_hashtag", r) for r in raw)
        record_usage("socialapis", items=len(raw), credits=1, note=f"hashtag:{tag}")
    return _filter_and_sort_items(out, skip_pinned=True)


def _parse_serper_date(raw: Any, now_utc: datetime | None = None) -> datetime | None:
    """Parse Serper relative dates ('15 minutes ago', '2 hours ago', '2h ago', '1 day ago') or absolute dates.

    Returns None when missing/unparseable so undated X posts fail closed instead of looking brand new.
    """
    if not raw:
        return None
    s = str(raw).strip()
    now = now_utc or datetime.now(timezone.utc)
    if s.lower() == "just now":
        return now
    m = re.match(
        r"^(?:about\s+)?(\d+)\s*(minute|min|mins|hour|hr|hrs|day|days|week|weeks|month|months|year|years|m|h|d|w)\s+ago$",
        s,
        flags=re.I,
    )
    if m:
        n = int(m.group(1))
        unit = m.group(2).lower()
        if unit in {"m", "min", "mins", "minute"}:
            return now - timedelta(minutes=n)
        if unit in {"h", "hr", "hrs", "hour"}:
            return now - timedelta(hours=n)
        if unit in {"d", "day", "days"}:
            return now - timedelta(days=n)
        if unit in {"w", "week", "weeks"}:
            return now - timedelta(weeks=n)
        if unit.startswith("mo"):
            return now - timedelta(days=30 * n)
        if unit.startswith("y"):
            return now - timedelta(days=365 * n)
    # Also handle singular forms like "1 hour ago" / "2 minutes ago"
    m2 = re.match(r"^(?:about\s+)?(\d+)\s+(minute|min|hour|hr|day|week|month|year)s?\s+ago$", s, flags=re.I)
    if m2:
        n = int(m2.group(1))
        unit = m2.group(2).lower()
        if unit.startswith("min"):
            return now - timedelta(minutes=n)
        if unit.startswith("h"):
            return now - timedelta(hours=n)
        if unit.startswith("day"):
            return now - timedelta(days=n)
        if unit.startswith("week"):
            return now - timedelta(weeks=n)
        if unit.startswith("month"):
            return now - timedelta(days=30 * n)
        if unit.startswith("year"):
            return now - timedelta(days=365 * n)
    return _parse_ts(s)


def fetch_ig_hashtag_candidates(hashtags: list[str], *, max_age_hours: int) -> list[dict[str, Any]]:
    if not hashtags:
        return []
    used_sc = set(load_used_ig_posts().get("used_shortcodes", []))
    now_utc = datetime.now(timezone.utc)

    adapters = [
        ("apify_hashtag", _fetch_hashtag_apify),
        ("ensembledata_hashtag", _fetch_hashtag_ensembledata),
        ("socialapis_hashtag", _fetch_hashtag_socialapis),
    ]
    items: list[dict[str, Any]] = []
    for name, fn in adapters:
        try:
            print(f"[watch_trending] Trying IG hashtag provider '{name}' on {hashtags[:4]}...", flush=True)
            items = fn(hashtags)
            print(f"[watch_trending] IG hashtag provider '{name}' returned {len(items)} raw item(s)", flush=True)
            break
        except (ProviderQuotaError, ProviderUnavailableError) as exc:
            print(f"[watch_trending] SKIP '{name}': {redact_secrets(exc, max_len=180)}", file=sys.stderr)
        except Exception as exc:
            print(f"[watch_trending] SKIP '{name}' error: {redact_secrets(exc, max_len=180)}", file=sys.stderr)

    if not items:
        print("[watch_trending] No IG hashtag items fetched (providers unavailable or unsupported); continuing cleanly.")
        return []

    kept: list[dict[str, Any]] = []
    for it in items:
        sc = str(it.get("shortcode") or "").strip()
        if not sc or sc in used_sc:
            continue
        if it.get("isPinned") or it.get("isPaidPartnership") or it.get("sponsored"):
            continue
        ok_age, age_reason = is_within_max_age(it.get("timestamp"), max_age_hours, now_utc=now_utc)
        if not ok_age:
            print(f"[watch_trending] {age_reason} (ig_hashtag): {sc}")
            continue
        dt = _parse_ts(it.get("timestamp"))
        if dt is None:
            continue
        cap = str(it.get("caption") or "").strip()
        if len(cap) < 25:
            continue
        kept.append({
            "kind": "ig_hashtag",
            "id": sc,
            "url": it.get("url") or f"https://www.instagram.com/p/{sc}/",
            "source": f"@{it.get('ownerUsername') or 'instagram'}",
            "text": cap,
            "title": cap[:120].replace("\n", " "),
            "source_image": str(it.get("displayUrl") or ""),
            "published_at": dt,
        })
    # Sort newest first so freshest trending moments are evaluated first
    kept.sort(key=lambda x: x["published_at"], reverse=True)
    return kept


# ---------------------------------------------------------------------------
# Source 2: X / Twitter Trends via Serper.dev /search (tbs="qdr:d")
# ---------------------------------------------------------------------------

# Trusted cricket / news X handles allowed when TRENDING_ALLOW_UNVERIFIED_X=false (default)
TRUSTED_X_HANDLES = {
    "cricbuzz", "espncricinfo", "cricinfo", "icc", "bcci", "starsportsindia",
    "foxcricket", "skycricket", "skysportscricket", "cricketcomau", "blackcaps",
    "englandcricket", "proteasmencsa", "pcb", "srilankacricket", "wisdencricket",
    "wisden", "cricketaus", "ipl", "cricketworldcup", "bbcsport", "reuters",
    "crictracker", "sportstarweb", "ndtvsports", "theguardian",
}
MIN_X_SNIPPET_CHARS = 80


def _is_trusted_x_handle(handle: str) -> bool:
    clean = re.sub(r"^@+", "", (handle or "").strip()).lower()
    if not clean:
        return False
    extra = {
        h.strip().lstrip("@").lower()
        for h in (os.getenv("TRENDING_TRUSTED_X_HANDLES") or "").split(",")
        if h.strip()
    }
    return clean in (TRUSTED_X_HANDLES | extra)


def _clean_source_snippet(text: str) -> str:
    """Strip URLs, hashtags, @mentions, and X/Twitter search boilerplate before length checks."""
    s = text or ""
    s = re.sub(r"https?://\S+", " ", s)
    s = re.sub(r"@[A-Za-z0-9_]+", " ", s)
    s = re.sub(r"#[A-Za-z0-9_]+", " ", s)
    s = re.sub(r"\bon\s+x\s*:\s*", " ", s, flags=re.I)
    s = re.sub(r"\bX\s*\(formerly\s+Twitter\)", " ", s, flags=re.I)
    s = re.sub(r"\s*[-|]\s*(?:X|Twitter)\s*$", "", s, flags=re.I)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _is_truncated_snippet(cleaned: str) -> bool:
    if not cleaned:
        return True
    if cleaned.endswith(("...", "…")) and len(cleaned) < 120:
        return True
    return False


def fetch_x_trend_candidates(x_queries: list[str], player_watch: list[str], *, max_age_hours: int = 6) -> list[dict[str, Any]]:
    api_key = (os.getenv("SERPER_API_KEY") or "").strip()
    if not api_key:
        print("[watch_trending] SERPER_API_KEY not set; skipping X/Twitter Serper trend search.")
        return []

    queries = list(x_queries)
    if not queries and player_watch:
        or_expr = " OR ".join(f'"{p}"' for p in player_watch[:5])
        queries = [f"site:x.com ({or_expr}) cricket"]

    used_urls = load_used_urls()
    headers = {"X-API-KEY": api_key, "Content-Type": "application/json"}
    seen: set[str] = set()
    kept: list[dict[str, Any]] = []

    for q in queries[:3]:
        payload = {"q": q, "tbs": "qdr:d", "num": 8}
        try:
            resp = requests.post(
                "https://google.serper.dev/search",
                headers=headers,
                json=payload,
                timeout=15,
            )
            if not resp.ok:
                print(
                    f"[watch_trending] Serper /search HTTP {resp.status_code}: "
                    f"{redact_secrets(resp.text, max_len=180)}",
                    file=sys.stderr,
                )
                continue
            data = resp.json() if resp.content else {}
            organic = data.get("organic") if isinstance(data, dict) else []
            if not isinstance(organic, list):
                continue
            print(f"[watch_trending] Serper X query '{q}' -> {len(organic)} organic hit(s)")
        except Exception as exc:
            print(
                f"[watch_trending] Serper /search error ({type(exc).__name__}: "
                f"{redact_secrets(exc, max_len=180)})",
                file=sys.stderr,
            )
            continue

        for hit in organic:
            if not isinstance(hit, dict):
                continue
            link = str(hit.get("link") or "").strip()
            title = str(hit.get("title") or "").strip()
            snippet = str(hit.get("snippet") or "").strip()
            if not link.startswith("http") or link in seen or link in used_urls:
                continue
            if not ("x.com/" in link.lower() or "twitter.com/" in link.lower()):
                continue
            # Extract handle cleanly and enforce trusted X handle allowlist by default
            m_handle = re.search(r"(?:x|twitter)\.com/([A-Za-z0-9_]+)", link, flags=re.I)
            raw_handle = m_handle.group(1) if m_handle else ""
            allow_unverified = (os.getenv("TRENDING_ALLOW_UNVERIFIED_X", "false").strip().lower() in {"1", "true", "yes", "on"})
            if not allow_unverified and not _is_trusted_x_handle(raw_handle):
                print(f"[watch_trending] SKIP_UNVERIFIED_X_HANDLE: @{raw_handle or 'unknown'} ({link})")
                continue

            combined = f"{title}\n{snippet}".strip()
            cleaned_snip = _clean_source_snippet(snippet or combined)
            if len(cleaned_snip) < MIN_X_SNIPPET_CHARS or _is_truncated_snippet(cleaned_snip):
                print(
                    f"[watch_trending] SKIP_SHORT_SOURCE_TEXT: @{raw_handle or 'unknown'} "
                    f"(clean_len={len(cleaned_snip)}<{MIN_X_SNIPPET_CHARS} or truncated) — {link}"
                )
                continue

            now_utc = datetime.now(timezone.utc)
            pub_dt = _parse_serper_date(hit.get("date"), now_utc=now_utc)
            ok_age, age_reason = is_within_max_age(pub_dt, max_age_hours, now_utc=now_utc)
            if not ok_age:
                print(f"[watch_trending] {age_reason} (x_trend): {link} (raw_date={hit.get('date')!r})")
                continue
            assert pub_dt is not None
            seen.add(link)
            slug = hashlib.sha1(link.encode("utf-8")).hexdigest()[:10]
            kept.append({
                "kind": "x_trend",
                "id": f"x_{slug}",
                "url": link,
                "source": raw_handle or "X",
                "source_platform": "x",
                "text": combined,
                "title": title or snippet[:120],
                "source_image": "",
                "published_at": pub_dt,
            })

    return kept


# ---------------------------------------------------------------------------
# Strict Anti-Spam / Quality Gate (Gemini, Lite-first via llm_client)
# ---------------------------------------------------------------------------

def evaluate_trending_candidate(cand: dict[str, Any], player_watch: list[str]) -> dict[str, Any]:
    """Verify candidate is genuine recent cricket news, stat, quote, or match moment."""
    spam_hit = _is_obvious_spam(f"{cand.get('title', '')} {cand.get('text', '')}")
    if spam_hit:
        return {
            "approved": False,
            "category": "spam_keyword",
            "subject_name": "",
            "headline_summary": "",
            "reason": f"Matched spam keyword '{spam_hit}'",
        }

    watch_str = ", ".join(player_watch[:10]) if player_watch else "(any international cricketer)"
    system_prompt = (
        "You are a strict cricket newsroom editor filtering social media hashtag/X trends. "
        "Return valid JSON ONLY."
    )
    user_prompt = f"""Evaluate this trending cricket post from {cand.get('kind')} ({cand.get('source')}):

URL: {cand.get('url')}
TEXT:
{cand.get('text', '')[:1200]}

Tracked top players (for priority context): {watch_str}

APPROVE (approved=true) ONLY if this is genuine, recent cricket:
- breaking news / injury / squad / retirement / transfer / contract
- notable match moment or result
- verified stat / record / milestone
- real player/coach/pundit quote

REJECT (approved=false) if this is:
- fan edit, montage, meme, wallpaper, or reaction-only caption with no news
- birthday wish / anniversary / tribute / "on this day" / throwback from past years
- betting, fantasy app, giveaway, merch, ticket, or self-promo spam
- unverified rumor, clickbait speculation, or gossip

Return JSON ONLY:
{{
  "approved": true/false,
  "category": "news|stat|quote|match_moment|fan_edit|birthday|throwback|promo_spam|rumor|other",
  "subject_name": "exact full player/team name if identifiable, else empty string",
  "headline_summary": "short 6-12 word factual summary",
  "reason": "brief reason"
}}
"""
    try:
        res = call_llm_json(system_prompt, user_prompt, provider="gemini", temperature=0.0, timeout=20)
        return {
            "approved": bool(res.get("approved", False)),
            "category": str(res.get("category") or "other"),
            "subject_name": str(res.get("subject_name") or "").strip(),
            "headline_summary": str(res.get("headline_summary") or cand.get("title", "")).strip(),
            "reason": str(res.get("reason") or ""),
        }
    except Exception as exc:
        return {
            "approved": False,
            "category": "llm_error",
            "subject_name": "",
            "headline_summary": "",
            "reason": f"Gemini gate unavailable: {redact_secrets(exc, max_len=140)}",
        }


def _mark_candidate_seen(cand: dict[str, Any], status: str, reason: str = "", media_id: str | None = None) -> None:
    if cand["kind"] == "ig_hashtag":
        save_used_ig_post(
            cand["id"],
            {
                "type": "trending_ig",
                "owner": cand["source"],
                "url": cand["url"],
                "publish_status": status,
                "reason": reason[:160],
                "ig_media_id": media_id,
            },
        )
    else:
        save_used_url(
            cand["url"],
            {
                "title": cand["title"][:140],
                "source": cand["source"],
                "type": "trending_x",
                "status": status,
                "reason": reason[:160],
                "ig_media_id": media_id,
            },
        )


def _run_streaming(cmd: list[str]) -> tuple[int, str]:
    proc = subprocess.Popen(
        cmd,
        cwd=ROOT_DIR,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )
    out: list[str] = []
    assert proc.stdout is not None
    for line in proc.stdout:
        print(line, end="", flush=True)
        out.append(line)
    return proc.wait(), "".join(out)


def run_cycle(*, max_age_hours: int, max_items: int, publish: bool, dry_run: bool) -> int:
    with pipeline_lock("watch_trending") as acquired:
        if not acquired:
            return 0

        targets = load_trending_targets()
        print(
            f"[watch_trending] Targets loaded: {len(targets['ig_hashtags'])} hashtags, "
            f"{len(targets['player_watch'])} players, {len(targets['x_queries'])} X queries"
        )

        candidates: list[dict[str, Any]] = []
        candidates.extend(fetch_ig_hashtag_candidates(targets["ig_hashtags"], max_age_hours=max_age_hours))
        candidates.extend(fetch_x_trend_candidates(targets["x_queries"], targets["player_watch"], max_age_hours=max_age_hours))
        print(f"[watch_trending] Total raw unused candidates: {len(candidates)}")

        if not candidates:
            print("[watch_trending] No trending candidates found. Exiting cleanly.")
            return 0

        processed = 0
        for cand in candidates:
            if processed >= max_items:
                break

            ok_age, age_reason = is_within_max_age(cand.get("published_at"), max_age_hours)
            if not ok_age:
                print(f"[watch_trending] {age_reason}: {cand['url']}")
                if not dry_run:
                    _mark_candidate_seen(cand, "skipped_old_or_no_timestamp", age_reason)
                continue

            tb_hit, tb_reason = is_throwback_or_old_news(cand["text"], cand["title"])
            if tb_hit:
                print(f"[watch_trending] SKIP_OLD_THROWBACK: {cand['url']} ({tb_reason})")
                if not dry_run:
                    _mark_candidate_seen(cand, "skipped_old_throwback", tb_reason)
                continue

            dup_pre = is_duplicate_story(cand["text"], headline=cand["title"])
            if dup_pre["is_duplicate"]:
                print(f"[watch_trending] {dup_pre['reason']} (pre-check): {cand['url']}")
                if not dry_run:
                    _mark_candidate_seen(cand, "skipped_duplicate_story", dup_pre["reason"])
                continue

            # Pre-LLM cooldown check (72h same-story, 6h same-player for distinct new events)
            pre_cd = check_subject_story_cooldown(headline=cand["title"], text=cand["text"], same_story_hours=72, same_player_hours=6)
            if pre_cd["skip"]:
                print(f"[watch_trending] SKIP COOLDOWN (pre-check): {cand['url']} ({pre_cd['reason']})")
                if not dry_run:
                    _mark_candidate_seen(cand, "skipped_cooldown", pre_cd["reason"])
                continue

            verdict = evaluate_trending_candidate(cand, targets["player_watch"])
            if not verdict["approved"]:
                print(
                    f"[watch_trending] REJECT ({verdict['category']}): {cand['url']} — {verdict['reason']}"
                )
                if not dry_run and verdict["category"] != "llm_error":
                    _mark_candidate_seen(cand, f"skipped_{verdict['category']}", verdict["reason"])
                continue

            dup_post = is_duplicate_story(
                cand["text"],
                subject_name=verdict["subject_name"],
                headline=verdict["headline_summary"],
            )
            if dup_post["is_duplicate"]:
                print(f"[watch_trending] {dup_post['reason']} (post-gate): {cand['url']}")
                if not dry_run:
                    _mark_candidate_seen(cand, "skipped_duplicate_story", dup_post["reason"])
                continue

            # Post-gate cooldown check (72h same-story, 6h same-player for distinct new events)
            post_cd = check_subject_story_cooldown(
                subject_name=verdict["subject_name"],
                headline=verdict["headline_summary"],
                text=cand["text"],
                same_story_hours=72,
                same_player_hours=6,
            )
            if post_cd["skip"]:
                print(f"[watch_trending] SKIP COOLDOWN (post-gate): {cand['url']} ({post_cd['reason']})")
                if not dry_run:
                    _mark_candidate_seen(cand, "skipped_cooldown", post_cd["reason"])
                continue

            ist_str = cand["published_at"].astimezone(IST_TZ).strftime("%Y-%m-%d %H:%M IST")
            print(
                f"[watch_trending] APPROVED ({verdict['category']}) [{cand['kind']}] {ist_str} | "
                f"subject='{verdict['subject_name']}' | headline='{verdict['headline_summary']}' | "
                f"url={cand['url']}"
            )
            if dry_run:
                print(f"  [dry-run] Would route via make_post.py (max_items={max_items}) — no render/publish.")
                processed += 1
                continue

            imp = score_post_importance(
                headline=verdict["headline_summary"],
                summary=cand["text"][:400],
                source=cand["source"],
                text=cand["text"],
            )
            imp_score = int(imp["score"])
            if not imp["pass"]:
                print(f"[watch_trending] SKIP LOW IMPORTANCE (score={imp_score}): {cand['url']} ({imp['reason']})")
                if not dry_run:
                    _mark_candidate_seen(cand, "skipped_low_importance", imp["reason"])
                    append_publish_log({"shortcode": cand["id"], "type": f"trending_{cand['kind']}", "media_kind": "post", "importance_score": imp_score, "media_id": None, "status": "skipped_low_importance", "url": cand["url"], "owner": cand["source"]})
                continue

            if publish:
                try:
                    usage, total = get_quota_status()
                    remaining = max(0, total - usage)
                    print(f"[watch_trending] Dynamic IG quota: {usage}/{total} (remaining={remaining})")
                    if remaining <= 0 or usage >= total:
                        print("[watch_trending] Quota exhausted; stopping cleanly.")
                        break
                except Exception as exc:
                    print(f"[watch_trending] WARN: Quota check failed ({redact_secrets(exc, max_len=180)})", file=sys.stderr)

            POSTS_DIR.mkdir(parents=True, exist_ok=True)
            out_png = POSTS_DIR / f"trend_{cand['id']}.png"
            out_txt = POSTS_DIR / f"trend_{cand['id']}.txt"
            if cand["kind"] == "ig_hashtag" or cand.get("source_platform") == "ig":
                src_type = "ig"
                formatted_source = format_source_credit("ig", cand["source"])
            else:
                url_lower = str(cand.get("url") or "").lower()
                if cand.get("source_platform") == "x" or "x.com/" in url_lower or "twitter.com/" in url_lower:
                    src_type = "x"
                    formatted_source = format_source_credit("x", cand["source"] or cand["url"])
                else:
                    src_type = "web"
                    formatted_source = format_source_credit("web", cand["url"] or cand["source"])

            cmd = [
                sys.executable, "-u", "pipeline/make_post.py",
                "--text", cand["text"],
                "--source", formatted_source,
                "--source-type", src_type,
                "--output", str(out_png),
                "--caption-out", str(out_txt),
            ]
            if cand.get("source_image"):
                cmd.extend(["--source-image", cand["source_image"]])
            if verdict["subject_name"]:
                cmd.extend(["--subject", verdict["subject_name"]])

            rc, output = _run_streaming(cmd)
            if rc != 0:
                print(f"[watch_trending] ERROR: make_post.py exited {rc} for {cand['id']}", file=sys.stderr)
                continue

            m_src = PHOTO_SOURCE_RE.search(output)
            photo_source = m_src.group(1) if m_src else "unknown"
            m_skip = SKIP_REASON_RE.search(output)
            skip_reason = m_skip.group(1) if m_skip else ""
            m_meta = POST_META_RE.search(output)
            meta = json.loads(m_meta.group(1)) if m_meta else {}

            if skip_reason == "insufficient_source_facts":
                pub_status = "skipped_insufficient_source_facts"
                print(f"[watch_trending] SKIP_INSUFFICIENT_SOURCE_FACTS: {cand['id']} -> marking seen.")
                _mark_candidate_seen(cand, pub_status, "insufficient_source_facts", media_id=None)
                append_publish_log({
                    "shortcode": cand["id"],
                    "type": f"trending_{cand['kind']}",
                    "media_id": None,
                    "status": pub_status,
                    "url": cand["url"],
                    "owner": formatted_source,
                })
                continue

            if skip_reason == "no_fresh_photo" or photo_source == "none":
                pub_status = "skipped_no_fresh_photo"
                print(f"[watch_trending] SKIP (no fresh photo): {cand['id']} -> marking seen.")
                _mark_candidate_seen(cand, pub_status, "no_fresh_photo", media_id=None)
                append_publish_log({
                    "shortcode": cand["id"],
                    "type": f"trending_{cand['kind']}",
                    "media_id": None,
                    "status": pub_status,
                    "url": cand["url"],
                    "owner": cand["source"],
                })
                continue

            pub_status = "rendered_only"
            media_id = None
            if publish:
                permalink = DEFAULT_PROFILE_URL
                tg_status = "telegram_skipped"
                if photo_source == "gradient":
                    pub_status = "skipped_gradient_fallback"
                    print(f"[watch_trending] QUALITY GATE: Skipping publish for {cand['id']} (blank gradient fallback).")
                else:
                    p_cmd = [
                        sys.executable, "-u", "pipeline/publish_ig.py",
                        "--media", str(out_png),
                        "--caption-file", str(out_txt),
                    ]
                    sidecar = out_png.with_suffix(".meta.json")
                    if sidecar.exists():
                        p_cmd.extend(["--meta-json", str(sidecar)])
                    p_rc, p_out = _run_streaming(p_cmd)
                    if p_rc == 0:
                        m_id = MEDIA_ID_RE.search(p_out)
                        media_id = m_id.group(1) if m_id else None
                        m_pl = PERMALINK_RE.search(p_out)
                        if m_pl:
                            permalink = m_pl.group(1)
                        pub_status = "published"
                    else:
                        pub_status = "publish_error"
                    if media_id:
                        tg_res = send_telegram_teaser(
                            media_kind="post",
                            permalink=permalink,
                            headline=str(meta.get("headline") or verdict["headline_summary"]),
                            context=cand["text"][:220],
                            image_path=out_png,
                            importance_score=imp_score,
                        )
                        tg_status = str(tg_res.get("status") or "telegram_skipped")
                trend_hashes = [h for h in [compute_image_dhash(out_png)] if h] if out_png.exists() else []
                append_publish_log({
                    "shortcode": cand["id"],
                    "type": f"trending_{cand['kind']}",
                    "media_kind": "trending_post",
                    "importance_score": imp_score,
                    "media_id": media_id,
                    "permalink": permalink if media_id else None,
                    "telegram_status": tg_status,
                    "status": pub_status,
                    "url": cand["url"],
                    "owner": cand["source"],
                    "source_handle": formatted_source,
                    "published_at": datetime.now(timezone.utc).isoformat(),
                    "subject_name": str(meta.get("subject_name") or verdict["subject_name"]),
                    "headline": str(meta.get("headline") or verdict["headline_summary"]),
                    "caption_excerpt": str(cand["text"] or "")[:240],
                    "visual_hashes": trend_hashes,
                })

            _mark_candidate_seen(cand, pub_status, verdict["reason"], media_id=media_id)
            if media_id:
                record_used_photo(str(meta.get("source_url") or ""))
                save_used_story(
                    headline=str(meta.get("headline") or verdict["headline_summary"]),
                    subject=str(meta.get("subject_name") or verdict["subject_name"]),
                    summary=cand["text"][:240],
                    source=cand["source"],
                    source_handle=formatted_source,
                    media_kind="trending_post",
                    visual_hashes=trend_hashes if publish else [],
                    ref_id=cand["id"],
                )
            processed += 1

        print(f"[watch_trending] Done. Processed {processed} trending item(s).")
        return processed


def main() -> int:
    parser = argparse.ArgumentParser(description="Discover & publish trending cricket IG hashtag / X moments.")
    parser.add_argument("--once", action="store_true", help="Run a single discovery check and exit.")
    parser.add_argument("--max-age-hours", type=int, default=6, help="Max IG hashtag post age in hours.")
    parser.add_argument("--max-items", type=int, default=1, help="Hard cap on items processed per run (default 1).")
    parser.add_argument("--publish", action="store_true", help="Auto-publish via pipeline/publish_ig.py.")
    parser.add_argument("--dry-run", action="store_true", help="Fetch, filter, and print candidates without rendering or publishing.")
    args = parser.parse_args()

    run_cycle(
        max_age_hours=args.max_age_hours,
        max_items=max(1, args.max_items),
        publish=args.publish,
        dry_run=args.dry_run,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
