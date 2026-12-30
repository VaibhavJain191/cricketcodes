"""Branded 1080x1350 Instagram static post generator with Gemini Vision OCR
and a mandatory 3-stage Gemini-verified player photo pipeline.

Photo Pipeline (NO unverified image is ever rendered or published):
  0. Verified local cache (output/photo_cache/<slug>/) — reuses only Gemini-verified
     photos (up to 5 per player, picking least-recently-used to avoid repeating frames).
  1. Stage 1 — Exact Wikipedia REST Summary + PageImages + Wikimedia Commons Category
     (Wikimedia-compliant User-Agent, skips disambiguation/non-cricket pages,
     rejects SVG/flags/logos/trophies/buildings/signatures and width < 400px/600px).
  2. Stage 2 — Strictly filtered ddgs Image Search (fallback only; tests
     backend='duckduckgo' first, requires player's last name in title/URL, rejects
     watermarked stock & junk URLs like cake/clipart/vector/logo/meme/pinterest).
  3. Stage 3 — Mandatory Gemini Vision Verification Gate on EVERY candidate image
     (is_real_photo, matches_cricket_context, matches_subject_name_or_team,
     has_unrelated_object=False, has_heavy_watermark_or_text=False, confidence >= 0.80).

Uses a unique temp file per run (never a stale shared output/_post_bg.jpg) and deletes
all temporary files in a finally: block.
"""

from __future__ import annotations

import argparse
import html
import json
import mimetypes
import os
import random
import re
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urljoin, urlsplit, urlunsplit

import requests
from dotenv import load_dotenv
from PIL import Image

ROOT_DIR = Path(__file__).resolve().parent.parent
OUTPUT_DIR = ROOT_DIR / "output"
TEMPLATE_PATH = ROOT_DIR / "templates" / "post_card.html"
BACKGROUNDS_DIR = ROOT_DIR / "assets" / "backgrounds"
PHOTO_CACHE_DIR = OUTPUT_DIR / "photo_cache"
USED_PHOTOS_PATH = OUTPUT_DIR / "used_photos.json"
USED_STORIES_PATH = OUTPUT_DIR / "used_stories.json"
DEFAULT_CLUSTERS = OUTPUT_DIR / "news_clusters.json"
DEFAULT_PNG = OUTPUT_DIR / "post.png"
DEFAULT_CAPTION = OUTPUT_DIR / "post_caption.txt"

load_dotenv(ROOT_DIR / ".env")

try:
    from pipeline.llm_client import call_llm_json
    from pipeline.security import redact_secrets
except ImportError:
    from llm_client import call_llm_json
    from security import redact_secrets

STANDARD_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
}
WIKI_HEADERS = {
    "User-Agent": "CricketCodesBot/1.0 (https://instagram.com/cricketcodes)",
    "Accept": "application/json, image/*;q=0.8",
}

JUNK_URL_KEYWORDS = (
    "clipart", "vector", "logo", "icon", "wallpaper", "cake", "recipe", "meme",
    "cartoon", "drawing", "coloring", "dinosaur", "spinosaurus", "dairy", "ghee",
    "shutterstock", "istockphoto", "vecteezy", "dreamstime", "123rf", "alamy",
    "gettyimages", "pinterest", "pinimg", "freepik", "zomato",
)
WIKI_SKIP_KEYWORDS = (
    "flag", "logo", "coat_of_arms", "icon", "signature", "autograph", "trophy",
    "stadium_map", "diagram", "chart", "map", "ground", "building", "pavilion",
    "scoreboard", "plaque", "stamp", "coin", "cartoon", "caricature", "svg",
)

MIN_WIKI_SUMMARY_WIDTH = 400
MIN_COMMONS_WIDTH = 600
MAX_WIKI_CANDIDATES = 6
MAX_DDGS_CANDIDATES = 8
MAX_ACTION_VISION_TRIES = 6
MAX_CACHED_PER_PLAYER = 5
MAX_USED_PHOTOS = 300
VISION_MIN_CONFIDENCE = 0.80
SAME_STORY_COOLDOWN_HOURS = 12
SAME_PLAYER_COOLDOWN_HOURS = 6

ACTION_FILENAME_HINTS = (
    "bowling", "batting", "match", "action", "test", "odi", "t20", "ashes",
    "cup", "wicket", "celebrat", "fielding", "catch", "stadium", "mcg", "lords",
    "oval", "vs", "2023", "2024", "2025", "2026", "ipl", "bbl", "wtc",
)
PORTRAIT_FILENAME_HINTS = (
    "portrait", "headshot", "mugshot", "press", "conference", "event", "award",
    "ceremony", "suit", "blazer", "cropped", "crop", "profile",
)
COOLDOWN_STOP_WORDS = {
    "the", "and", "for", "with", "from", "that", "this", "his", "her", "are",
    "was", "were", "has", "have", "had", "over", "into", "about", "after", "before",
    "cricket", "player", "update", "news", "says", "will", "could", "would", "what",
    "who", "how", "why", "its", "their", "out", "new", "more", "most", "very",
    "still", "just", "now", "set", "gets", "got", "been", "being", "than", "then",
}
TRACKING_QUERY_PARAMS = {"fbclid", "gclid", "mc_cid", "mc_eid", "ref"}


def _slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", (name or "unknown").lower()).strip("_") or "unknown"


# ---------------------------------------------------------------------------
# Canonical Source Credit Formatter (reused by all lanes, cards & captions)
# ---------------------------------------------------------------------------

WEB_OUTLET_MAP: dict[str, str] = {
    "espncricinfo.com": "ESPNcricinfo",
    "cricinfo.com": "ESPNcricinfo",
    "espncricinfo": "ESPNcricinfo",
    "cricinfo": "ESPNcricinfo",
    "cricbuzz.com": "Cricbuzz",
    "cricbuzz": "Cricbuzz",
    "icc-cricket.com": "ICC",
    "icc": "ICC",
    "bbc.com": "BBC Sport",
    "bbc.co.uk": "BBC Sport",
    "bbc sport": "BBC Sport",
    "bbc cricket": "BBC Sport",
    "bbc": "BBC Sport",
    "cricket.com.au": "Cricket Australia",
    "cricket australia": "Cricket Australia",
    "wisden.com": "Wisden",
    "wisden": "Wisden",
    "ndtv.com": "NDTV Sports",
    "ndtv sports": "NDTV Sports",
    "ndtv": "NDTV Sports",
    "skysports.com": "Sky Sports",
    "sky sports": "Sky Sports",
    "sky sports cricket": "Sky Sports",
    "sportstar.thehindu.com": "Sportstar",
    "sportstar": "Sportstar",
    "thehindu.com": "The Hindu",
    "indianexpress.com": "Indian Express",
    "hindustantimes.com": "Hindustan Times",
    "indiatimes.com": "Times of India",
    "crictracker.com": "CricTracker",
    "cricketaddictor.com": "Cricket Addictor",
    "theguardian.com": "The Guardian",
    "reuters.com": "Reuters",
    "bcci.tv": "BCCI",
    "ecb.co.uk": "ECB",
    "foxsports.com.au": "Fox Sports",
}
_TRAILING_CREDIT_RE = re.compile(r"^\s*(?:source|credit)\s*:\s*.*$", re.IGNORECASE)
_IG_RESERVED_PATHS = {"p", "reel", "reels", "stories", "tv", "explore", "accounts"}
_X_RESERVED_PATHS = {"i", "search", "hashtag", "home", "explore", "intent", "share"}


def _domain_to_outlet(raw: str) -> str:
    candidate = raw.strip()
    if candidate.startswith(("http://", "https://")) or candidate.lower().startswith("www.") or re.search(r"[a-z0-9-]+\.[a-z]{2,}/", candidate, re.I):
        url_for_parse = candidate if candidate.startswith(("http://", "https://")) else f"https://{candidate}"
        host = (urlsplit(url_for_parse).netloc or "").lower().split(":", 1)[0]
        for prefix in ("www.", "m.", "amp.", "sports."):
            if host.startswith(prefix):
                host = host[len(prefix):]
        # Exact match first, then parent domain match
        if host in WEB_OUTLET_MAP:
            return WEB_OUTLET_MAP[host]
        for dom, label in WEB_OUTLET_MAP.items():
            if "." in dom and (host == dom or host.endswith("." + dom)):
                return label
        root = host.split(".")[0] if host else candidate
        return root.replace("-", " ").title() if root else "Cricket News"

    cleaned = candidate.lstrip("@").strip()
    lower = cleaned.lower()
    if lower in WEB_OUTLET_MAP:
        return WEB_OUTLET_MAP[lower]
    return cleaned or "Cricket News"


def _infer_source_type(raw_source: str) -> str:
    s = (raw_source or "").strip()
    lower = s.lower()
    if "instagram.com/" in lower:
        return "ig"
    if "x.com/" in lower or "twitter.com/" in lower:
        return "x"
    if s.startswith(("http://", "https://")) or lower.startswith("www."):
        return "web"
    stripped = s.lstrip("@").strip()
    if stripped.lower() in WEB_OUTLET_MAP and not s.startswith("@"):
        return "web"
    if stripped.lower() in WEB_OUTLET_MAP and stripped.lower() in {"espncricinfo", "cricinfo", "bbc", "bbc sport", "ndtv", "ndtv sports", "wisden"}:
        return "web"
    if s.startswith("@") and " " not in stripped:
        return "ig"
    return "web"


def format_source_credit(source_type: str, raw_source: str) -> str:
    """Canonical source credit formatter reused on cards, overlays, and captions.

    - ig        : '@handle' (lowercase, URL/duplicate '@@' stripped)
    - web / rss : Clean outlet name ONLY (NO '@', URL/www/paths stripped)
    - x/twitter : '@Handle' for real X handles, or clean outlet name (no '@') for article URLs
    """
    raw = (raw_source or "").strip()
    st = (source_type or "auto").strip().lower()
    if st in {"auto", ""}:
        st = _infer_source_type(raw)

    if st == "ig":
        if "instagram.com/" in raw.lower():
            path_parts = [p for p in urlsplit(raw if raw.startswith("http") else f"https://{raw}").path.split("/") if p]
            if not path_parts or path_parts[0].lower() in _IG_RESERVED_PATHS:
                return "@instagram"
            raw = path_parts[0]
        handle = re.sub(r"^@+", "", raw.strip()).strip().strip("/").lower()
        handle = re.sub(r"[^a-z0-9._]", "", handle)
        return f"@{handle}" if handle else "@instagram"

    if st in {"web", "rss", "yt"}:
        return _domain_to_outlet(raw.lstrip("@").strip())

    if st in {"x", "twitter"}:
        lower = raw.lower()
        if lower.startswith(("http://", "https://")) or lower.startswith("www."):
            parsed = urlsplit(raw if lower.startswith("http") else f"https://{raw}")
            host = (parsed.netloc or "").lower()
            if "x.com" in host or "twitter.com" in host:
                parts = [p for p in parsed.path.split("/") if p]
                if parts and parts[0].lower() not in _X_RESERVED_PATHS:
                    handle = re.sub(r"[^A-Za-z0-9_]", "", parts[0])
                    if handle:
                        return f"{handle} (X)"
                return "X"
            # Non-X article URL -> clean outlet name without @
            return _domain_to_outlet(raw)

        # Keep idempotent if already formatted as "Handle (X)"
        cleaned = re.sub(r"\s*\(X\)\s*$", "", raw.strip(), flags=re.IGNORECASE).strip()
        cleaned = re.sub(r"^X:\s*", "", cleaned, flags=re.IGNORECASE).strip()
        cleaned = re.sub(r"^@+", "", cleaned).strip()
        if cleaned and " " not in cleaned and re.match(r"^[A-Za-z0-9_]{1,15}$", cleaned):
            return f"{cleaned} (X)"
        return _domain_to_outlet(cleaned)

    return _domain_to_outlet(raw)


def _enforce_exact_credit_line(caption: str, label: str, formatted_credit: str) -> str:
    """Strip any Gemini-rewritten Source:/Credit: trailing line and append the exact formatted line."""
    lines = (caption or "").rstrip().splitlines()
    while lines and (not lines[-1].strip() or _TRAILING_CREDIT_RE.match(lines[-1])):
        lines.pop()
    body = "\n".join(lines).rstrip()
    credit_line = f"{label}: {formatted_credit}"
    return f"{body}\n\n{credit_line}".strip() if body else credit_line


def format_final_caption_with_hashtags(
    caption: str,
    label: str,
    formatted_credit: str,
    *,
    required_tag: str = "#CricketCodes",
    fallback_tags: tuple[str, ...] = ("#CricketNews", "#IndianCricket"),
    max_hashtags: int = 5,
) -> str:
    """Order caption strictly as:
      1. Body (hook, context, engagement trigger)
      2. Exact credit line (`Source:` or `Credit:`)
      3. Final line: 3–5 unique sanitized hashtags (always including #CricketCodes, capped <= 5)
    """
    tag_re = re.compile(r"#[^\s#]+")
    collected: list[str] = []
    seen_lower: set[str] = set()

    def _add_tag(raw_tag: str) -> None:
        cleaned = re.sub(r"[^A-Za-z0-9_]", "", raw_tag.lstrip("#"))
        if not cleaned or cleaned.isdigit():
            return
        low = cleaned.lower()
        if low not in seen_lower:
            seen_lower.add(low)
            collected.append(f"#{cleaned}")

    body_lines: list[str] = []
    for ln in (caption or "").splitlines():
        if _TRAILING_CREDIT_RE.match(ln):
            continue
        stripped = ln.strip()
        if stripped and all(tok.startswith("#") for tok in stripped.split()):
            for tok in stripped.split():
                _add_tag(tok)
            continue
        # Extract any inline hashtags from body lines into the final hashtag line? Keep body natural, just track them
        for tok in tag_re.findall(ln):
            _add_tag(tok)
        body_lines.append(ln.rstrip())

    while body_lines and not body_lines[-1].strip():
        body_lines.pop()
    body = re.sub(r"\n{3,}", "\n\n", "\n".join(body_lines)).strip()

    # Ensure branded tag (#CricketCodes) is ALWAYS present and total <= max_hashtags
    req_clean = "#" + re.sub(r"[^A-Za-z0-9_]", "", required_tag.lstrip("#"))
    other_tags = [t for t in collected if t.lower() != req_clean.lower()]
    for fb in fallback_tags:
        if len(other_tags) + 1 >= 3:
            break
        fb_clean = "#" + re.sub(r"[^A-Za-z0-9_]", "", fb.lstrip("#"))
        if fb_clean.lower() != req_clean.lower() and fb_clean.lower() not in {t.lower() for t in other_tags}:
            other_tags.append(fb_clean)

    final_tags = ([req_clean] + other_tags)[:max_hashtags]
    credit_line = f"{label}: {formatted_credit}"
    tag_line = " ".join(final_tags)
    if body:
        return f"{body}\n\n{credit_line}\n{tag_line}"
    return f"{credit_line}\n{tag_line}"


# ---------------------------------------------------------------------------
# Used Photos Rolling History (output/used_photos.json, last 300 URLs)
# ---------------------------------------------------------------------------

def normalize_photo_url(url: str) -> str:
    """Normalize a photo URL for reliable duplicate detection without colliding distinct files."""
    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
        scheme = parts.scheme.lower()
        netloc = parts.netloc.lower()
        path = parts.path.rstrip("/")
        filtered_q = [
            (k, v)
            for k, v in parse_qsl(parts.query, keep_blank_values=False)
            if not k.lower().startswith("utm_") and k.lower() not in TRACKING_QUERY_PARAMS
        ]
        filtered_q.sort()
        query = urlencode(filtered_q)
        return urlunsplit((scheme, netloc, path, query, ""))
    except Exception:
        return raw.split("#", 1)[0].rstrip("/")


def load_used_photos() -> list[str]:
    if not USED_PHOTOS_PATH.exists():
        return []
    try:
        raw = json.loads(USED_PHOTOS_PATH.read_text(encoding="utf-8"))
        items = raw.get("used_urls", []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
        out: list[str] = []
        seen: set[str] = set()
        for item in items:
            norm = normalize_photo_url(str(item))
            if norm and norm not in seen:
                seen.add(norm)
                out.append(norm)
        return out[-MAX_USED_PHOTOS:]
    except Exception as exc:
        print(f"[used_photos] WARN: Could not load {USED_PHOTOS_PATH.name}: {exc}", file=sys.stderr)
        return []


def record_used_photo(url: str) -> bool:
    """Record a photo URL ONLY after a post is actually published live."""
    norm = normalize_photo_url(url)
    if not norm:
        return False
    urls = load_used_photos()
    if norm in urls:
        urls.remove(norm)
    urls.append(norm)
    urls = urls[-MAX_USED_PHOTOS:]
    USED_PHOTOS_PATH.parent.mkdir(parents=True, exist_ok=True)
    USED_PHOTOS_PATH.write_text(
        json.dumps(
            {
                "used_urls": urls,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            },
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    print(f"[used_photos] Recorded published photo URL (total={len(urls)}/{MAX_USED_PHOTOS}): {norm}")
    return True


# ---------------------------------------------------------------------------
# Same-Player / Same-Story Cooldown (uses output/used_stories.json)
# ---------------------------------------------------------------------------

def _norm_subject(name: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9\s]+", " ", (name or "").lower())).strip()


def _headline_keywords(text: str, subject_norm: str = "") -> set[str]:
    subj_tokens = set(subject_norm.split()) if subject_norm else set()
    return {
        w
        for w in re.findall(r"[a-z0-9]+", (text or "").lower())
        if len(w) >= 3 and w not in COOLDOWN_STOP_WORDS and w not in subj_tokens
    }


def _scoreline_signatures(text: str) -> set[str]:
    s = (text or "").lower()
    sigs: set[str] = set()
    for pat in (
        r"\b\d{1,3}/\d{1,2}\b",
        r"\b\d{1,3}\s*(?:for|-)\s*\d{1,2}\b",
        r"\b\d{1,3}\s*(?:wickets?|runs?|not out|off\s+\d+)\b",
        r"\b(?:five-for|5-for|fifer|hat-trick|century|hundred|double century|fifty|duck)\b",
    ):
        for m in re.findall(pat, s):
            sigs.add(re.sub(r"\s+", " ", m).strip())
    return sigs


def check_subject_story_cooldown(
    *,
    subject_name: str = "",
    headline: str = "",
    text: str = "",
    stories_path: Path = USED_STORIES_PATH,
    same_story_hours: int = SAME_STORY_COOLDOWN_HOURS,
    same_player_hours: int = SAME_PLAYER_COOLDOWN_HOURS,
) -> dict[str, Any]:
    """Check if the same player/story was already published recently in used_stories.json.

    Rules:
      1. 12h same-story cooldown: same normalized player + overlapping headline/text keywords.
      2. 6h same-player cap: max 1 post per player per 6h UNLESS the new headline clearly
         represents a different event or scoreline (distinct scoreline/stat signature + low overlap).
    """
    default_res = {
        "skip": False,
        "reason": "no_cooldown_hit",
        "matched_ref_id": None,
        "matched_subject": "",
        "matched_headline": "",
        "hours_ago": None,
    }
    if not stories_path.exists():
        return default_res

    try:
        raw = json.loads(stories_path.read_text(encoding="utf-8"))
        stories = raw.get("stories", []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
    except Exception:
        return default_res

    now = datetime.now(timezone.utc)
    subj_norm = _norm_subject(subject_name)
    cand_headline = (headline or text[:180]).strip()
    cand_blob = f"{cand_headline} {text}".strip()
    cand_blob_norm = f" {_norm_subject(cand_blob)} "
    cand_sigs = _scoreline_signatures(cand_headline)

    for st in reversed(stories):
        ts_raw = st.get("timestamp")
        if not ts_raw:
            continue
        try:
            dt = datetime.fromisoformat(str(ts_raw).replace("Z", "+00:00"))
            if not dt.tzinfo:
                dt = dt.replace(tzinfo=timezone.utc)
        except Exception:
            continue
        hours_ago = (now - dt).total_seconds() / 3600.0
        if hours_ago < 0 or hours_ago > same_story_hours:
            continue

        old_subj_raw = str(st.get("subject") or "").strip()
        old_subj = _norm_subject(old_subj_raw)
        if not old_subj:
            continue

        # Match explicitly by subject_name, OR pre-LLM when the known player's full name appears in candidate text
        same_player = False
        if subj_norm:
            same_player = (subj_norm == old_subj) or (
                len(old_subj.split()) >= 2 and (old_subj in subj_norm or subj_norm in old_subj)
            )
        elif len(old_subj) >= 5 and len(old_subj.split()) >= 2:
            same_player = f" {old_subj} " in cand_blob_norm

        if not same_player:
            continue

        old_headline = str(st.get("headline") or "")
        old_summary = str(st.get("summary") or "")
        new_kw = _headline_keywords(cand_headline, old_subj)
        old_kw = _headline_keywords(f"{old_headline} {old_summary[:120]}", old_subj)
        shared = new_kw & old_kw
        overlap = (len(shared) / min(len(new_kw), len(old_kw))) if (new_kw and old_kw) else 0.0

        # Rule 1: 12h same-player + overlapping story keywords
        if overlap >= 0.35 or len(shared) >= 2:
            return {
                "skip": True,
                "reason": (
                    f"same_story_12h: '{old_subj_raw}' posted {hours_ago:.1f}h ago "
                    f"(overlap={overlap:.2f}, shared={sorted(shared)[:4]})"
                ),
                "matched_ref_id": st.get("ref_id"),
                "matched_subject": old_subj_raw,
                "matched_headline": old_headline,
                "hours_ago": round(hours_ago, 2),
            }

        # Rule 2: 6h same-player cap unless clearly a different event/scoreline
        if hours_ago <= same_player_hours:
            old_sigs = _scoreline_signatures(old_headline)
            has_new_scoreline = bool(cand_sigs - old_sigs)
            if has_new_scoreline and overlap < 0.25:
                continue
            return {
                "skip": True,
                "reason": (
                    f"player_cooldown_6h: '{old_subj_raw}' already posted {hours_ago:.1f}h ago "
                    f"(no distinct new scoreline; overlap={overlap:.2f})"
                ),
                "matched_ref_id": st.get("ref_id"),
                "matched_subject": old_subj_raw,
                "matched_headline": old_headline,
                "hours_ago": round(hours_ago, 2),
            }

    return default_res


def load_story_input(clusters_path: Path, text: str | None, source: str | None) -> tuple[str, str]:
    if text:
        return text.strip(), (source or "Cricket News").strip()

    if not clusters_path.exists():
        raise FileNotFoundError(
            f"Missing {clusters_path}. Run pipeline/fetch_news.py or pass --text and --source."
        )

    data = json.loads(clusters_path.read_text(encoding="utf-8"))
    pool = data.get("verified_clusters") or data.get("all_clusters") or []
    if not pool:
        raise ValueError(f"No clusters found in {clusters_path}")

    top = pool[0]
    stories = top.get("stories") or []
    lead = stories[0] if stories else {}
    story_text = (
        f"Headline: {top.get('headline', '')}\n"
        f"Summary: {lead.get('summary', '')}"
    ).strip()
    sources = top.get("sources") or []
    source_name = (source or (sources[0] if sources else lead.get("source", "Cricket News"))).strip()
    return story_text, source_name


def load_source_image_for_vision(source_image: str | None) -> tuple[bytes | None, str]:
    """Download/read source IG image strictly into memory for Gemini Vision OCR."""
    if not source_image:
        return None, "image/jpeg"

    candidate = Path(source_image)
    if candidate.exists():
        mime = mimetypes.guess_type(str(candidate))[0] or "image/jpeg"
        print(f"[make_post] Loaded local --source-image for Vision OCR: {candidate.name} ({mime})")
        return candidate.read_bytes(), mime

    if source_image.startswith(("http://", "https://")):
        try:
            resp = requests.get(source_image, headers=STANDARD_HEADERS, timeout=15)
            resp.raise_for_status()
            ctype = resp.headers.get("Content-Type", "image/jpeg").split(";", 1)[0].strip().lower()
            if not ctype.startswith("image/"):
                ctype = "image/jpeg"
            print(f"[make_post] Downloaded --source-image into memory for Vision OCR ({len(resp.content):,} bytes, {ctype})")
            return resp.content, ctype
        except Exception as exc:
            print(f"[make_post] WARN: Could not download --source-image for Vision ({exc})", file=sys.stderr)
    return None, "image/jpeg"


def generate_post_copy(
    story_text: str,
    source_name: str,
    image_bytes: bytes | None = None,
    image_mime_type: str = "image/jpeg",
) -> dict[str, Any]:
    system_prompt = (
        "You are a sports social media editor crafting high-engagement 4:5 Instagram news cards "
        "for cricket fans. Stay strictly faithful to the provided facts and any text visible in "
        "the attached source image. Return valid JSON ONLY."
    )
    vision_note = (
        "An image from the source Instagram post is attached. FIRST carefully read and extract "
        "ALL text written on the source image (names, headlines, scores, overlays). Combine that "
        "extracted text with the caption below so the headline ALWAYS explicitly names the primary "
        "player (e.g. 'Ollie Pope', NEVER vague descriptions like 'The Surrey wicketkeeper-batter')."
        if image_bytes
        else "Read the story below and ALWAYS name the primary player directly in the headline when one is mentioned."
    )
    user_prompt = f"""Create copy for a branded 1080x1350 cricket Instagram post optimized for reach, saves, shares, and Instagram/Google search SEO.

{vision_note}

SOURCE: {source_name}
CAPTION / STORY:
{story_text}

CAPTION RULES (CRITICAL — 2026 REACH & SENDABILITY, ZERO HIDDEN TEXT):
- STRICT ANTI-HALLUCINATION: Use ONLY facts explicitly stated in the provided source text (and attached image text, if any). Do NOT invent quotes, rapid-fire questions, dismissal claims, opponents, scores, or extra anecdotes. If the source text does not contain a clear, self-contained verifiable cricket fact, return "skip": true and "skip_reason": "insufficient_source_facts".
- Line 1 (<= 125 chars, shown before ...more): Lead immediately with the searchable player/team/franchise/board/match name plus a sharp hook, stat, or clear match context. NO filler openers ("Breaking update:", "Huge news:") or emoji walls.
- Lines 2-3: 1-2 concise factual context lines (strictly sourced — ZERO invented stats or numbers) explaining why the story matters.
- Engagement / Send trigger line: ONE natural question, debate prompt, or "Send this to a friend who..." line tied directly to the story (NO clickbait or "double-tap if you agree" bait). If poll_question_options is non-null, this question MUST directly match those options.
- Credit line: Exact line `Source: {source_name}` right above the hashtags.
- Final line: 3-5 hashtags (MAX 5, never in a first comment): #CricketCodes + 2 specific player/team/franchise/tournament tags + 1-2 niche cricket tags (e.g., #CricketNews, #IndianCricket). No hyphens/punctuation inside tags.

Return JSON ONLY with exact keys:
{{
  "skip": false,
  "skip_reason": "",
  "extracted_image_text": "exact text read from the attached source image (empty string if no image)",
  "subject_name": "exact full name of the primary player/person featured (e.g. 'Ollie Pope')",
  "tag": "2-word broadcast badge e.g. TEST CRICKET",
  "headline": "punchy uppercase-ready headline explicitly naming subject_name, MAX 10 words",
  "subheadline": "1 crisp factual sentence (12-24 words)",
  "image_query": "clean photo search query (e.g. 'Ollie Pope England cricket')",
  "alt_text": "1 concise descriptive sentence (<=220 chars) naming player, teams, match/league, and factual context (ZERO #hashtags, no keyword stuffing, never invent visual actions)",
  "poll_question_options": ["Option 1 (<=25 chars)", "Option 2 (<=25 chars)"] or null if a poll makes no sense (e.g. injury/retirement/condolence),
  "venue_hint": "detected stadium or city name, or null",
  "caption": "full Instagram caption following all rules above"
}}
"""
    data = call_llm_json(
        system_prompt,
        user_prompt,
        provider="gemini",
        image_bytes=image_bytes,
        image_mime_type=image_mime_type,
    )
    try:
        from pipeline.publish_ig import sanitize_alt_text, sanitize_caption
    except ImportError:
        from publish_ig import sanitize_alt_text, sanitize_caption

    caption = str(data.get("caption", "")).strip()
    caption = format_final_caption_with_hashtags(
        caption,
        "Source",
        source_name,
        required_tag="#CricketCodes",
        fallback_tags=("#CricketNews", "#IndianCricket"),
        max_hashtags=5,
    )
    data["caption"] = sanitize_caption(caption)
    data["alt_text"] = sanitize_alt_text(data.get("alt_text"))
    return data


# ---------------------------------------------------------------------------
# Competition Gender & League Inference + Safe Face Framing Helpers
# ---------------------------------------------------------------------------

_OBJ_POS_RE = re.compile(
    r"^(left|center|right|\d{1,3}(?:\.\d+)?%)\s+(top|center|bottom|\d{1,3}(?:\.\d+)?%)$",
    re.IGNORECASE,
)


def infer_competition_context(headline: str, text: str = "") -> dict[str, Any]:
    """Infer competition_gender ('mens'|'womens'|None), canonical league_name,
    negative search exclusions, and opposite-league rejection terms.
    """
    blob = f" {headline or ''} {text or ''} ".lower()

    # Check explicit women's leagues/terms FIRST so "WBBL" / "WPL" never match "BBL" / "IPL"
    if re.search(r"\bwbbl\b", blob) or "women's big bash" in blob or "womens big bash" in blob:
        return {
            "competition_gender": "womens",
            "league_name": "WBBL",
            "exclude_terms": ["-men's"],
            "opposite_keywords": ("men's big bash", "mens big bash", "men's bbl"),
        }
    if re.search(r"\bwpl\b", blob) or "women's premier league" in blob or "womens premier league" in blob:
        return {
            "competition_gender": "womens",
            "league_name": "WPL",
            "exclude_terms": ["-men's"],
            "opposite_keywords": ("men's ipl", "mens ipl"),
        }
    if re.search(r"\b(women'?s|female|ladies|wcl|wt20|wodi|wtest)\b", blob):
        league = ""
        if re.search(r"\bbbl\b|big bash", blob):
            league = "WBBL"
        elif re.search(r"\bipl\b", blob):
            league = "WPL"
        elif "the hundred" in blob:
            league = "The Hundred women's"
        elif "ashes" in blob:
            league = "Women's Ashes"
        elif "world cup" in blob:
            league = "Women's World Cup"
        return {
            "competition_gender": "womens",
            "league_name": league,
            "exclude_terms": ["-men's"],
            "opposite_keywords": ("men's", "mens "),
        }

    # Men's domestic & franchise competitions
    if re.search(r"\bbbl\b|big bash", blob):
        return {
            "competition_gender": "mens",
            "league_name": "BBL",
            "exclude_terms": ["-WBBL", "-women", "-womens"],
            "opposite_keywords": ("wbbl", "women's big bash", "womens big bash", "women's", "womens", "women "),
        }
    if re.search(r"\bipl\b|indian premier league", blob):
        return {
            "competition_gender": "mens",
            "league_name": "IPL",
            "exclude_terms": ["-WPL", "-women", "-womens"],
            "opposite_keywords": ("wpl", "women's premier league", "womens premier league", "women's", "womens", "women "),
        }
    if "vijay hazare" in blob:
        return {
            "competition_gender": "mens",
            "league_name": "Vijay Hazare Trophy",
            "exclude_terms": ["-women", "-womens"],
            "opposite_keywords": ("wbbl", "wpl", "women's", "womens", "women "),
        }
    if "ranji" in blob:
        return {
            "competition_gender": "mens",
            "league_name": "Ranji Trophy",
            "exclude_terms": ["-women", "-womens"],
            "opposite_keywords": ("wbbl", "wpl", "women's", "womens", "women "),
        }
    if "syed mushtaq" in blob or re.search(r"\bsmat\b", blob):
        return {
            "competition_gender": "mens",
            "league_name": "Syed Mushtaq Ali Trophy",
            "exclude_terms": ["-women", "-womens"],
            "opposite_keywords": ("wbbl", "wpl", "women's", "womens", "women "),
        }
    if "sheffield shield" in blob:
        return {
            "competition_gender": "mens",
            "league_name": "Sheffield Shield",
            "exclude_terms": ["-women", "-womens"],
            "opposite_keywords": ("wbbl", "wpl", "women's", "womens", "women "),
        }
    if re.search(r"\b(psl|cpl|sa20|ilt20|mlc|wtc|world test championship)\b", blob):
        m = re.search(r"\b(psl|cpl|sa20|ilt20|mlc|wtc|world test championship)\b", blob)
        league = (m.group(1) or "").upper() if m else ""
        if league == "WORLD TEST CHAMPIONSHIP":
            league = "WTC"
        return {
            "competition_gender": "mens",
            "league_name": league,
            "exclude_terms": ["-women", "-womens"],
            "opposite_keywords": ("wbbl", "wpl", "women's", "womens", "women "),
        }
    if re.search(r"\bmen'?s\b", blob):
        return {
            "competition_gender": "mens",
            "league_name": "",
            "exclude_terms": ["-women", "-womens"],
            "opposite_keywords": ("wbbl", "wpl", "women's", "womens", "women "),
        }

    return {
        "competition_gender": None,
        "league_name": "",
        "exclude_terms": [],
        "opposite_keywords": (),
    }


def _has_opposite_league_keyword(title: str, image_url: str, page_url: str, comp_ctx: dict[str, Any] | None) -> str | None:
    if not comp_ctx:
        return None
    opp = comp_ctx.get("opposite_keywords") or ()
    if not opp:
        return None
    blob = f" {title} {image_url} {page_url} ".lower()
    for kw in opp:
        if kw in blob:
            return kw
    return None


def _compute_safe_object_position(
    raw_pos: str | None,
    face_box: Any,
) -> tuple[str, list[float] | None, bool]:
    """Return (css_object_position, normalized_face_box_0_1, edge_or_logo_collision).

    Ensures faces stay cleanly framed with top headroom above the headline card and
    clear of the top-right logo badge.
    """
    norm_box: list[float] | None = None
    collision = False
    if isinstance(face_box, (list, tuple)) and len(face_box) == 4:
        try:
            vals = [float(v) for v in face_box]
            # Accept either [0..1] or [0..1000]
            if max(vals) > 1.5:
                vals = [v / 1000.0 for v in vals]
            ymin, xmin, ymax, xmax = [max(0.0, min(1.0, v)) for v in vals]
            if ymax > ymin and xmax > xmin:
                norm_box = [round(ymin, 3), round(xmin, 3), round(ymax, 3), round(xmax, 3)]
                cx = (xmin + xmax) / 2.0
                # Flag severely cropped face at extreme frame edges or jammed under top-right logo badge
                if ymin <= 0.015 or xmin <= 0.015 or xmax >= 0.985 or (xmax >= 0.88 and ymin <= 0.16):
                    collision = True
                # Compute safe object-position biased upward so head keeps generous headroom
                px = max(18, min(82, round(cx * 100)))
                py = max(8, min(35, round(max(0.0, ymin - 0.06) * 100)))
                return f"{px}% {py}%", norm_box, collision
        except Exception:
            norm_box = None

    cleaned = re.sub(r"\s+", " ", str(raw_pos or "").strip().lower())
    if cleaned and _OBJ_POS_RE.match(cleaned):
        # Never allow plain 'center center' / '50% 50%' to slice heads off tall portraits
        if cleaned in {"center center", "50% 50%"}:
            return "center 20%", norm_box, collision
        return cleaned, norm_box, collision
    return "center 20%", norm_box, collision


DEAD_CRAWLER_HOSTS = (
    "lookaside.instagram.com",
    "lookaside.fbsbx.com",
    "fbsbx.com",
    "cdninstagram.com",
)
TRUSTED_MATCH_DOMAINS_QUERY = (
    "(site:espncricinfo.com OR site:cricbuzz.com OR site:icc-cricket.com "
    "OR site:cricket.com.au OR site:bbc.com/sport)"
)
SERIOUS_TONE_KEYWORDS = (
    "ruled out", "injury", "injured", "surgery", "hospital", "illness",
    "security", "threat", "attack", "banned", "suspended", "fined", "arrest",
    "controversy", "retires", "retirement", "dies", "passed away", "condolence",
    "mourns", "scandal", "corruption", "fixing", "visa", "pulled out", "withdraw",
    "heart", "fracture", "hamstring", "concussion",
)
KNOWN_CRICKET_TEAMS = (
    "South Africa", "New Zealand", "Sri Lanka", "West Indies", "Hong Kong",
    "Papua New Guinea", "Afghanistan", "Australia", "Bangladesh", "England",
    "India", "Ireland", "Netherlands", "Pakistan", "Scotland", "Zimbabwe",
    "Melbourne Stars", "Melbourne Renegades", "Perth Scorchers", "Sydney Sixers",
    "Sydney Thunder", "Brisbane Heat", "Adelaide Strikers", "Hobart Hurricanes",
    "Royal Challengers Bengaluru", "Royal Challengers Bangalore", "Mumbai Indians",
    "Chennai Super Kings", "Kolkata Knight Riders", "Sunrisers Hyderabad",
    "Rajasthan Royals", "Delhi Capitals", "Punjab Kings", "Gujarat Titans",
    "Lucknow Super Giants", "Tamil Nadu", "Karnataka", "Maharashtra", "Saurashtra",
    "Bengal", "Delhi", "Mumbai", "Vidarbha", "Kerala", "Baroda", "Haryana",
    "Punjab", "Gujarat", "Uttar Pradesh", "Rajasthan", "Madhya Pradesh",
    "RCB", "CSK", "MI", "KKR", "SRH", "RR", "DC", "PBKS", "GT", "LSG",
)


def _is_dead_crawler_url(url: str) -> str | None:
    """Return matched blocked host if URL points to a dead Meta/crawler host."""
    raw = (url or "").strip()
    if not raw:
        return None
    try:
        host = urlsplit(raw).netloc.lower()
    except Exception:
        host = raw.lower()
    for bad in DEAD_CRAWLER_HOSTS:
        if host == bad or host.endswith("." + bad) or bad in host:
            return bad
    return None


def _extract_known_teams(text: str) -> list[str]:
    blob = f" {text or ''} "
    found: list[tuple[int, str]] = []
    used_spans: list[tuple[int, int]] = []
    # Match longest team names first so "Melbourne Stars" beats shorter substrings
    for team in sorted(KNOWN_CRICKET_TEAMS, key=len, reverse=True):
        m = re.search(rf"(?<![A-Za-z]){re.escape(team)}(?![A-Za-z])", blob, flags=re.I)
        if not m:
            continue
        span = m.span()
        if any(not (span[1] <= s or span[0] >= e) for s, e in used_spans):
            continue
        used_spans.append(span)
        found.append((span[0], team))
    found.sort(key=lambda x: x[0])
    return [t for _, t in found]


def classify_post_kind(headline: str, text: str = "", subject_name: str = "") -> dict[str, Any]:
    """Classify a story as 'match_update' or 'player_news' and extract clean entities."""
    combined = f"{headline or ''} {text or ''}".strip()
    lower = combined.lower()
    head_lower = (headline or "").lower()

    teams = _extract_known_teams(headline or "")
    if len(teams) < 2:
        # Check body text if headline only named one team
        body_teams = _extract_known_teams(combined)
        for t in body_teams:
            if t not in teams:
                teams.append(t)
            if len(teams) >= 2:
                break

    # Generic "Team A vs/beat Team B" regex fallback when teams aren't in dictionary
    if len(teams) < 2:
        m_pair = re.search(
            r"\b([A-Z][A-Za-z]+(?:\s+[A-Z][A-Za-z]+){0,2})\s+(?:vs\.?|versus|beat|beats|defeat|defeats|defeated|edge|stun|thrash)\s+([A-Z][A-Za-z]+(?:\s+[A-Z][A-Za-z]+){0,2})\b",
            headline or "",
        )
        if m_pair:
            t1 = m_pair.group(1).strip()
            t2 = m_pair.group(2).strip()
            noise = {"injury", "surgery", "form", "back", "record", "critics", "time", "odds", "fears", "doubts"}
            if t1.lower() not in noise and t2.lower() not in noise:
                teams = [t1, t2]

    has_score_or_result = bool(
        re.search(
            r"\b(vs\.?|versus|beat|beats|won by|win by|defeat|defeated|wickets?|runs?|innings?|chase|chased|target|scoreline|all out|day\s+[1-5]|stumps|match report|post-match|clinch|clinched)\b",
            head_lower,
        )
        or re.search(r"\b\d{1,3}/\d{1,2}\b", head_lower)
    )
    has_strong_result = bool(
        re.search(r"\b(beat|beats|won by|win by|defeat|defeated|chase|chased|target|scoreline|all out|stumps|clinched)\b", head_lower)
        or re.search(r"\b\d{1,3}/\d{1,2}\b", head_lower)
    )
    has_serious_player_topic = any(k in head_lower for k in SERIOUS_TONE_KEYWORDS) or any(
        k in lower for k in ("ruled out", "injury", "injured", "surgery", "security", "threat", "banned", "suspended", "retirement", "retires")
    )

    if has_serious_player_topic and not has_strong_result:
        post_kind = "player_news"
    elif len(teams) >= 2 and has_score_or_result:
        post_kind = "match_update"
    elif has_strong_result:
        post_kind = "match_update"
    else:
        post_kind = "player_news"

    comp_ctx = infer_competition_context(headline, text)
    league = str(comp_ctx.get("league_name") or "").strip()
    team_or_league = league or (teams[0] if teams else "")

    return {
        "post_kind": post_kind,
        "teams": teams[:2],
        "team_or_league": team_or_league,
        "league_name": league,
        "competition_gender": comp_ctx.get("competition_gender"),
    }


def _build_clean_entity_query(
    *,
    post_info: dict[str, Any],
    subject_name: str,
    comp_ctx: dict[str, Any],
) -> str:
    """Build a clean entity-only Serper /images query — NEVER uses raw headline words."""
    gender = comp_ctx.get("competition_gender")
    league = str(comp_ctx.get("league_name") or "").strip()
    excl_terms = list(comp_ctx.get("exclude_terms") or [])
    site_excl = "-site:instagram.com -site:facebook.com"
    excl = " ".join(excl_terms + [site_excl]).strip()
    gender_tok = "women's" if gender == "womens" else ("men's" if gender == "mens" else "")
    teams = post_info.get("teams") or []

    if post_info.get("post_kind") == "match_update" and len(teams) >= 2:
        parts = [f"{teams[0]} vs {teams[1]}", gender_tok, league, "cricket", excl]
    else:
        entity = subject_name.strip() or (teams[0] if teams else "")
        team_or_league = " ".join(x for x in (gender_tok, league) if x).strip()
        if not team_or_league and teams and teams[0].lower() != entity.lower():
            team_or_league = teams[0]
        parts = [entity, team_or_league, "cricket", excl]

    return re.sub(r"\s+", " ", " ".join(p for p in parts if p)).strip()


# ---------------------------------------------------------------------------
# Stage 3: Mandatory Gemini Vision Verification Gate
# ---------------------------------------------------------------------------

def verify_candidate_with_vision(
    *,
    image_bytes: bytes,
    mime_type: str,
    subject_name: str,
    headline: str,
    source_label: str,
    source_url: str,
    competition_gender: str | None = None,
    league_name: str = "",
) -> tuple[bool, dict[str, Any]]:
    """Strict Gemini Vision gate — returns (accepted, verdict_dict).

    Checks:
      - Identity, cricket context, real photo, zero unrelated objects/watermarks
      - Match/action preference (`is_match_action`, `photo_style`, `action_score`)
      - Strict Men's vs Women's & League consistency (`gender_or_league_conflict`)
      - Tone/context appropriateness (`matches_tone_and_context`) & no museum/statue/framed-jersey (`is_unrelated_or_museum`)
      - Face framing & headroom (`face_box`, `recommended_object_position`, `face_severely_cropped_or_edge`)
    """
    gender_rule = ""
    if competition_gender == "mens":
        gender_rule = (
            f"5) STRICT GENDER/LEAGUE RULE: This story is MEN'S cricket"
            f"{f' ({league_name})' if league_name else ''}. "
            "Set apparent_gender='womens' and gender_or_league_conflict=true if the photo shows women cricketers, "
            "WBBL, WPL, or a women's match/uniform/branding. "
        )
    elif competition_gender == "womens":
        gender_rule = (
            f"5) STRICT GENDER/LEAGUE RULE: This story is WOMEN'S cricket"
            f"{f' ({league_name})' if league_name else ''}. "
            "Set apparent_gender='mens' and gender_or_league_conflict=true if the photo shows men cricketers "
            "or a men's-only league match. "
        )

    system_prompt = "You are a strict cricket photo editor. Return valid JSON ONLY."
    user_prompt = (
        f"You are a strict cricket photo editor. Subject expected: '{subject_name}'. "
        f"Story headline: '{headline}'. Expected competition: gender={competition_gender or 'any'}, "
        f"league={league_name or 'any'}. Look closely at this image and respond in strict JSON: "
        '{"is_real_photo": bool, "matches_cricket_context": bool, '
        '"matches_subject_name_or_team": bool, "has_unrelated_object": bool, '
        '"has_heavy_watermark_or_text": bool, "is_match_action": bool, '
        '"matches_tone_and_context": bool, "is_unrelated_or_museum": bool, '
        '"photo_style": "match_action|celebration|training|press_event|portrait_headshot|other", '
        '"action_score": 0.0-1.0, "apparent_gender": "mens|womens|unclear", '
        '"apparent_league": "string", "gender_or_league_conflict": bool, '
        '"face_box": [ymin, xmin, ymax, xmax] or null, '
        '"recommended_object_position": "center 20%", '
        '"face_severely_cropped_or_edge": bool, '
        '"confidence": 0.0-1.0, "what_is_pictured": "short description"}. '
        "Rules: "
        "1) Mark has_unrelated_object=true for food, dance, costumes, memes, cartoons, unrelated celebrities, logos, or diagrams. "
        "2) Mark has_heavy_watermark_or_text=true for stock watermarks, news headline graphics, scorecards, or embedded text overlays. "
        "3) Mark matches_subject_name_or_team=false if it clearly shows a different person/sport/object. "
        "4) Mark is_match_action=true ONLY when players are wearing cricket kit on the field/pitch/stadium "
        "(bowling, batting, fielding, wicketkeeping, celebrating, or walking out in a match). "
        "Mark is_match_action=false for static headshots, Wikipedia mugshots, studio portraits, press conferences, or civilian clothes. "
        "Set action_score near 1.0 for crisp on-field action/celebration photos, 0.4-0.6 for training, and <=0.25 for static portraits/press photos. "
        f"{gender_rule}"
        "6) face_box is normalized 0.0-1.0 [ymin, xmin, ymax, xmax] around the primary player's head/face (null if wide stadium shot). "
        "Set face_severely_cropped_or_edge=true if the player's head/face is cut off at the frame border or jammed tightly against the extreme top-right corner. "
        "recommended_object_position should be a CSS object-position like 'center 18%' or '45% 20%' leaving generous top headroom. "
        "7) Mark matches_tone_and_context=false if the photo's mood/context clashes with the headline (e.g., dancing, partying, trophy celebration, or joking photo on an injury, surgery, security, ban, controversy, retirement, or serious news headline). "
        "8) Mark is_unrelated_or_museum=true for framed jerseys, statues, wax figures, museum displays, plaques, studio promos, or memorabilia."
    )
    try:
        verdict = call_llm_json(
            system_prompt,
            user_prompt,
            provider="gemini",
            temperature=0.0,
            image_bytes=image_bytes,
            image_mime_type=mime_type or "image/jpeg",
            timeout=20,
        )
    except Exception as exc:
        print(
            f"[verify_photo] REJECT ({source_label}) Gemini Vision error: {redact_secrets(exc, max_len=180)} | url={source_url}",
            file=sys.stderr,
        )
        return False, {
            "what_is_pictured": f"vision_error: {redact_secrets(exc, max_len=120)}",
            "confidence": 0.0,
            "is_match_action": False,
            "action_score": 0.0,
            "object_position": "center 20%",
            "face_box": None,
        }

    is_real = bool(verdict.get("is_real_photo", False))
    cricket_ok = bool(verdict.get("matches_cricket_context", False))
    subject_ok = bool(verdict.get("matches_subject_name_or_team", False))
    unrelated = bool(verdict.get("has_unrelated_object", True))
    watermarked = bool(verdict.get("has_heavy_watermark_or_text", True))
    is_match_action = bool(verdict.get("is_match_action", False))
    tone_ok = bool(verdict.get("matches_tone_and_context", True))
    is_museum = bool(verdict.get("is_unrelated_or_museum", False))
    photo_style = str(verdict.get("photo_style") or ("match_action" if is_match_action else "other")).strip()
    apparent_gender = str(verdict.get("apparent_gender") or "unclear").strip().lower()
    apparent_league = str(verdict.get("apparent_league") or "").strip()
    gender_conflict_flag = bool(verdict.get("gender_or_league_conflict", False))
    face_edge_flag = bool(verdict.get("face_severely_cropped_or_edge", False))

    try:
        conf = float(verdict.get("confidence", 0.0))
    except Exception:
        conf = 0.0
    try:
        action_score = float(verdict.get("action_score", 0.8 if is_match_action else 0.2))
    except Exception:
        action_score = 0.8 if is_match_action else 0.2
    desc = str(verdict.get("what_is_pictured", "")).strip()

    object_position, norm_face_box, box_collision = _compute_safe_object_position(
        verdict.get("recommended_object_position"),
        verdict.get("face_box"),
    )

    reasons: list[str] = []
    if not is_real:
        reasons.append("not_real_photo")
    if not cricket_ok:
        reasons.append("not_cricket_context")
    if not subject_ok:
        reasons.append("wrong_subject_or_team")
    if unrelated:
        reasons.append("has_unrelated_object")
    if watermarked:
        reasons.append("heavy_watermark_or_text")
    if not tone_ok:
        reasons.append("tone_or_context_mismatch")
    if is_museum:
        reasons.append("unrelated_or_museum")
    if conf < VISION_MIN_CONFIDENCE:
        reasons.append(f"low_confidence({conf:.2f}<{VISION_MIN_CONFIDENCE:.2f})")

    # Hard gender / league conflict check
    blob_check = f"{apparent_league} {desc}".lower()
    if gender_conflict_flag:
        reasons.append(f"gender_league_conflict(expected={competition_gender},got={apparent_gender}/{apparent_league})")
    elif competition_gender == "mens" and (
        apparent_gender == "womens" or any(k in blob_check for k in ("wbbl", "wpl", "women's", "womens"))
    ):
        reasons.append(f"gender_league_conflict(expected=mens,got={apparent_gender}/{apparent_league})")
    elif competition_gender == "womens" and apparent_gender == "mens":
        reasons.append(f"gender_league_conflict(expected=womens,got=mens/{apparent_league})")

    # Reject severely cropped faces / top-right logo collision
    if face_edge_flag or box_collision:
        reasons.append("face_cropped_or_logo_collision")

    accepted = len(reasons) == 0
    if accepted:
        print(
            f"[verify_photo] ACCEPT ({source_label}) conf={conf:.2f} action={is_match_action} "
            f"style={photo_style} action_score={action_score:.2f} gender={apparent_gender} "
            f"tone_ok={tone_ok} museum={is_museum} pos='{object_position}' | pictured='{desc}' | url={source_url}"
        )
    else:
        print(
            f"[verify_photo] REJECT ({source_label}) reasons={','.join(reasons)} | "
            f"conf={conf:.2f} | pictured='{desc}' | url={source_url}"
        )
    return accepted, {
        **verdict,
        "confidence": conf,
        "is_match_action": is_match_action,
        "matches_tone_and_context": tone_ok,
        "is_unrelated_or_museum": is_museum,
        "photo_style": photo_style,
        "action_score": round(action_score, 2),
        "apparent_gender": apparent_gender,
        "apparent_league": apparent_league,
        "object_position": object_position,
        "face_box": norm_face_box,
        "what_is_pictured": desc,
        "rejection_reasons": reasons,
    }


def _download_bytes_and_dims(
    url: str,
    *,
    headers: dict[str, str],
    min_width: int = 400,
    timeout: int = 12,
) -> tuple[bytes, str, int, int] | None:
    try:
        resp = requests.get(url, headers=headers, timeout=timeout)
        if resp.status_code != 200:
            print(f"[fetch_photo] Skip HTTP {resp.status_code}: {url}")
            return None
        if len(resp.content) < 10_000:
            print(f"[fetch_photo] Skip too small ({len(resp.content)} bytes): {url}")
            return None
        ctype = resp.headers.get("Content-Type", "image/jpeg").split(";", 1)[0].strip().lower()
        lower_url = url.lower().split("?", 1)[0]
        if "svg" in ctype or lower_url.endswith(".svg"):
            print(f"[fetch_photo] Skip SVG: {url}")
            return None
        if "avif" in ctype or lower_url.endswith(".avif"):
            print(f"[fetch_photo] Skip AVIF (unsupported by Pillow pipeline): {url}")
            return None
        if "mpo" in ctype or lower_url.endswith(".mpo"):
            print(f"[fetch_photo] Skip MPO format: {url}")
            return None
        with Image.open(BytesIO(resp.content)) as img:
            fmt = (img.format or "JPEG").upper()
            if fmt in {"AVIF", "MPO"} or fmt not in {"JPEG", "JPG", "PNG", "WEBP"}:
                print(f"[fetch_photo] Skip unsupported format '{fmt}': {url}")
                return None
            w, h = img.size
            if w < min_width:
                print(f"[fetch_photo] Skip narrow image ({w}x{h} < {min_width}px): {url}")
                return None
            mime = "image/png" if fmt == "PNG" else ("image/webp" if fmt == "WEBP" else "image/jpeg")
        return resp.content, mime, w, h
    except Exception as exc:
        print(f"[fetch_photo] Skip download/decode error ({type(exc).__name__}: {redact_secrets(exc, max_len=120)}): {url}", file=sys.stderr)
        return None


# ---------------------------------------------------------------------------
# Source Article og:image Extractor (clean newsroom match photos)
# ---------------------------------------------------------------------------

_OG_META_RE = re.compile(
    r'<meta[^>]+(?:property|name)=["\'](?:og:image|twitter:image)["\'][^>]+content=["\']([^"\']+)["\']|'
    r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\'](?:og:image|twitter:image)["\']',
    re.IGNORECASE,
)


def fetch_article_og_candidates(article_url: str | None) -> list[dict[str, Any]]:
    """Fetch clean og:image / twitter:image from a source news article as a high-priority candidate."""
    raw_url = (article_url or "").strip()
    if not raw_url.startswith(("http://", "https://")):
        return []
    try:
        resp = requests.get(
            raw_url,
            headers={**STANDARD_HEADERS, "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8"},
            timeout=10,
        )
        if resp.status_code != 200:
            print(f"[stage0_og] Article HTTP {resp.status_code}: {raw_url}")
            return []
        head_html = resp.text[:40_000]
        seen: set[str] = set()
        candidates: list[dict[str, Any]] = []
        for m in _OG_META_RE.finditer(head_html):
            found = html.unescape((m.group(1) or m.group(2) or "").strip())
            if not found:
                continue
            full_url = urljoin(raw_url, found)
            lower = full_url.lower()
            if full_url in seen or lower.endswith(".svg"):
                continue
            if _is_junk_ddgs_candidate("", full_url, "") or any(
                bad in lower for bad in ("/logo", "default_image", "placeholder", "favicon")
            ):
                continue
            seen.add(full_url)
            candidates.append({
                "source": "article_og",
                "url": full_url,
                "min_width": 600,
                "title": "article og:image",
                "headers": STANDARD_HEADERS,
                "is_action_priority": True,
            })
        if candidates:
            print(f"[stage0_og] Found {len(candidates)} og:image candidate(s) from {raw_url}")
        return candidates[:2]
    except Exception as exc:
        print(f"[stage0_og] WARN: Failed to fetch article og:image ({type(exc).__name__}: {exc})", file=sys.stderr)
        return []


# ---------------------------------------------------------------------------
# Stage 1: Wikimedia Commons Match/Action Photos vs Wikipedia Lead Portrait
# ---------------------------------------------------------------------------

def _is_cricket_wiki_page(data: dict[str, Any]) -> bool:
    if data.get("type") == "disambiguation":
        return False
    text = f"{data.get('description', '')} {data.get('extract', '')}".lower()
    return any(k in text for k in ("cricket", "cricketer", "batter", "batsman", "bowler", "sport"))


def _wiki_url_ok(url: str) -> bool:
    lower = url.lower()
    return not any(k in lower for k in WIKI_SKIP_KEYWORDS)


def _commons_action_rank(title: str, w: int, h: int) -> tuple[int, float]:
    lower = (title or "").lower()
    action_hits = sum(1 for k in ACTION_FILENAME_HINTS if k in lower)
    portrait_hits = sum(1 for k in PORTRAIT_FILENAME_HINTS if k in lower)
    # Higher score = more likely a fresh on-field match/action photo
    score = action_hits * 2 - portrait_hits * 3
    aspect_dist = abs((w / max(1, h)) - 0.85)
    return (-score, aspect_dist)


def collect_wikimedia_commons_candidates(subject_name: str) -> list[dict[str, Any]]:
    """Collect match/action photos from Wikimedia Commons Category + file search."""
    clean = subject_name.strip()
    if not clean:
        return []

    commons_hits: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    def _collect_pages(pages: list[dict[str, Any]]) -> None:
        for pg in pages:
            pg_title = str(pg.get("title") or "")
            if not _wiki_url_ok(pg_title):
                continue
            info = (pg.get("imageinfo") or [{}])[0]
            mime = str(info.get("mime") or "").lower()
            w = int(info.get("width") or 0)
            h = int(info.get("height") or 0)
            url = str(info.get("url") or "")
            if mime in {"image/jpeg", "image/png"} and w >= MIN_COMMONS_WIDTH and h >= 400 and url:
                if url not in seen_urls and _wiki_url_ok(url):
                    seen_urls.add(url)
                    commons_hits.append({"title": pg_title, "url": url, "w": w, "h": h})

    # 1a. Category:{subject_name}
    try:
        resp = requests.get(
            "https://commons.wikimedia.org/w/api.php",
            headers=WIKI_HEADERS,
            params={
                "action": "query",
                "generator": "categorymembers",
                "gcmtitle": f"Category:{clean}",
                "gcmtype": "file",
                "gcmnamespace": 6,
                "gcmlimit": 25,
                "prop": "imageinfo",
                "iiprop": "url|size|mime",
                "format": "json",
            },
            timeout=15,
        )
        if resp.status_code == 200:
            pages = list(((resp.json().get("query") or {}).get("pages") or {}).values())
            _collect_pages(pages)
        else:
            print(f"[stage1_commons] Category HTTP {resp.status_code} for 'Category:{clean}'")
    except Exception as exc:
        print(f"[stage1_commons] Category lookup error for '{clean}': {exc}", file=sys.stderr)

    # 1b. Commons file search for action photos (broadens pool beyond a single lead portrait)
    try:
        resp = requests.get(
            "https://commons.wikimedia.org/w/api.php",
            headers=WIKI_HEADERS,
            params={
                "action": "query",
                "generator": "search",
                "gsrsearch": f"{clean} cricket",
                "gsrnamespace": 6,
                "gsrlimit": 15,
                "prop": "imageinfo",
                "iiprop": "url|size|mime",
                "format": "json",
            },
            timeout=15,
        )
        if resp.status_code == 200:
            last_name = clean.split()[-1].lower()
            pages = [
                pg
                for pg in ((resp.json().get("query") or {}).get("pages") or {}).values()
                if last_name in str(pg.get("title") or "").lower()
            ]
            _collect_pages(pages)
        else:
            print(f"[stage1_commons] Search HTTP {resp.status_code} for '{clean} cricket'")
    except Exception as exc:
        print(f"[stage1_commons] Search lookup error for '{clean}': {exc}", file=sys.stderr)

    commons_hits.sort(key=lambda c: _commons_action_rank(c["title"], c["w"], c["h"]))
    out = [
        {
            "source": "wikimedia_commons",
            "url": hit["url"],
            "min_width": MIN_COMMONS_WIDTH,
            "title": hit["title"],
            "headers": WIKI_HEADERS,
            "is_action_priority": True,
        }
        for hit in commons_hits[:MAX_WIKI_CANDIDATES]
    ]
    print(f"[stage1_commons] Collected {len(out)} Commons match/action candidate(s) for '{clean}'")
    return out


def collect_wikipedia_lead_candidates(subject_name: str) -> list[dict[str, Any]]:
    """LAST-RESORT fallback: Wikipedia REST Summary / PageImages lead portrait."""
    clean = subject_name.strip()
    if not clean:
        return []

    candidates: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    def _add(url: str, title: str = "") -> None:
        if not url or url in seen_urls or not _wiki_url_ok(url):
            return
        seen_urls.add(url)
        candidates.append({
            "source": "wikipedia_lead",
            "url": url,
            "min_width": MIN_WIKI_SUMMARY_WIDTH,
            "title": title,
            "headers": WIKI_HEADERS,
            "is_action_priority": False,
        })

    for title in (clean, f"{clean} (cricketer)"):
        try:
            encoded = quote(title.replace(" ", "_"), safe="")
            resp = requests.get(
                f"https://en.wikipedia.org/api/rest_v1/page/summary/{encoded}",
                headers=WIKI_HEADERS,
                timeout=12,
            )
            if resp.status_code != 200:
                print(f"[fallback_wiki] REST summary HTTP {resp.status_code} for '{title}'")
                continue
            data = resp.json()
            if not _is_cricket_wiki_page(data):
                print(f"[fallback_wiki] Skip non-cricket/disambiguation page: '{title}' (type={data.get('type')})")
                continue
            orig = (data.get("originalimage") or {}).get("source")
            thumb = (data.get("thumbnail") or {}).get("source")
            if orig:
                _add(orig, data.get("title", title))
            elif thumb:
                _add(thumb, data.get("title", title))
            pi = requests.get(
                "https://en.wikipedia.org/w/api.php",
                headers=WIKI_HEADERS,
                params={
                    "action": "query",
                    "titles": data.get("title", title),
                    "redirects": 1,
                    "prop": "pageimages",
                    "piprop": "original|thumbnail",
                    "pithumbsize": 1200,
                    "format": "json",
                },
                timeout=12,
            )
            if pi.ok:
                for page in ((pi.json().get("query") or {}).get("pages") or {}).values():
                    pi_thumb = (page.get("thumbnail") or {}).get("source")
                    pi_orig = (page.get("original") or {}).get("source")
                    if pi_thumb:
                        _add(pi_thumb, page.get("title", title))
                    if pi_orig:
                        _add(pi_orig, page.get("title", title))
            if candidates:
                break
        except Exception as exc:
            print(f"[fallback_wiki] REST summary error for '{title}': {exc}", file=sys.stderr)

    print(f"[fallback_wiki] Collected {len(candidates)} Wikipedia lead fallback candidate(s) for '{clean}'")
    return candidates[:3]


# ---------------------------------------------------------------------------
# Stage 2: Match/Action-First Strictly Filtered ddgs Image Search
# ---------------------------------------------------------------------------

def _extract_context_hint(headline: str, subject_name: str) -> str:
    """Pull compact opponent/series terms from headline for sharper action photo queries."""
    subj_tokens = set(_norm_subject(subject_name).split())
    words = re.findall(r"[A-Za-z0-9]+", headline or "")
    # Common country-name prefixes that must not be stripped from team names
    keep_prefixes = {"new", "south", "west", "sri", "hong", "papua"}
    keep: list[str] = []
    skip_words = (COOLDOWN_STOP_WORDS - keep_prefixes) | {"vs", "versus", "returns", "return", "squad"}
    i = 0
    while i < len(words) and len(keep) < 3:
        w = words[i]
        lw = w.lower()
        if lw in subj_tokens or len(lw) < 2 or lw in skip_words:
            i += 1
            continue
        if lw in keep_prefixes and i + 1 < len(words) and words[i + 1][0].isupper():
            pair = f"{w} {words[i + 1]}"
            if pair.lower() not in {k.lower() for k in keep}:
                keep.append(pair)
            i += 2
            continue
        if w.isupper() or w[0].isupper() or lw in {"test", "odi", "t20", "ipl", "bbl", "wtc", "ashes"}:
            if lw not in {k.lower() for k in keep}:
                keep.append(w)
        i += 1
    return " ".join(keep)


def _is_junk_ddgs_candidate(title: str, image_url: str, page_url: str) -> bool:
    blob = f"{title} {image_url} {page_url}".lower()
    return any(bad in blob for bad in JUNK_URL_KEYWORDS)


def collect_ddgs_candidates(
    subject_name: str,
    query_fallback: str = "",
    headline: str = "",
    comp_ctx: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    clean_subj = subject_name.strip()
    ctx_info = comp_ctx or infer_competition_context(headline, query_fallback)
    gender = ctx_info.get("competition_gender")
    league = str(ctx_info.get("league_name") or "").strip()
    excl = " ".join(ctx_info.get("exclude_terms") or [])
    gender_tok = "women's" if gender == "womens" else ("men's" if gender == "mens" else "")
    ctx = _extract_context_hint(headline, clean_subj)

    qualifier = " ".join(x for x in (gender_tok, league) if x).strip()
    suffix_excl = f" {excl}" if excl else ""
    queries: list[str] = []
    if clean_subj:
        if ctx:
            queries.append(f"{clean_subj} {ctx} {qualifier} cricket match photo{suffix_excl}".strip())
        queries.append(f"{clean_subj} {qualifier} bowling batting cricket action{suffix_excl}".strip())
        queries.append(f"{clean_subj} {qualifier} cricket match{suffix_excl}".strip())
    elif query_fallback:
        queries.append(f"{query_fallback} {qualifier} cricket match photo{suffix_excl}".strip())

    # Dedupe queries while preserving order
    queries = [re.sub(r"\s+", " ", q).strip() for q in dict.fromkeys(queries)]
    last_name = clean_subj.split()[-1].lower() if clean_subj else ""

    try:
        from ddgs import DDGS
    except ImportError:
        print("[stage2_ddgs] WARN: ddgs not installed; skipping.", file=sys.stderr)
        return []

    seen_urls: set[str] = set()
    candidates: list[dict[str, Any]] = []

    for search_query in queries:
        if len(candidates) >= MAX_DDGS_CANDIDATES:
            break
        raw_results: list[dict[str, Any]] = []
        # Test backend='duckduckgo' first as requested; fallback to 'auto'
        for backend in ("duckduckgo", "auto"):
            try:
                with DDGS(timeout=10) as ddgs:
                    raw_results = list(
                        ddgs.images(
                            query=search_query,
                            type_image="photo",
                            safesearch="moderate",
                            size="Large",
                            max_results=12,
                            backend=backend,
                        )
                    )
                if raw_results:
                    print(f"[stage2_ddgs] Query '{search_query}' -> {len(raw_results)} raw results (backend='{backend}')")
                    break
            except Exception as exc:
                print(f"[stage2_ddgs] backend='{backend}' failed for '{search_query}' ({type(exc).__name__}: {exc})", file=sys.stderr)

        for r in raw_results:
            title = str(r.get("title") or "")
            img_url = str(r.get("image") or "")
            page_url = str(r.get("url") or "")
            src_domain = str(r.get("source") or "")
            w = int(r.get("width") or 0)
            h = int(r.get("height") or 0)

            norm_u = normalize_photo_url(img_url)
            if not img_url or norm_u in seen_urls:
                continue
            if _is_junk_ddgs_candidate(title, img_url, page_url):
                print(f"[stage2_ddgs] Pre-filter reject (junk/stock): src={src_domain} title='{title[:55]}'")
                continue
            opp_hit = _has_opposite_league_keyword(title, img_url, page_url, ctx_info)
            if opp_hit:
                print(f"[stage2_ddgs] Pre-filter reject (opposite league/gender '{opp_hit}'): src={src_domain} title='{title[:55]}'")
                continue
            haystack = f"{title} {img_url} {page_url}".lower()
            if last_name and last_name not in haystack:
                print(f"[stage2_ddgs] Pre-filter reject (missing '{last_name}'): src={src_domain} title='{title[:55]}'")
                continue
            if w and w < 600:
                print(f"[stage2_ddgs] Pre-filter reject (small {w}x{h}): src={src_domain}")
                continue

            seen_urls.add(norm_u)
            candidates.append({
                "source": "ddgs",
                "url": img_url,
                "min_width": 600,
                "title": title,
                "ddgs_source": src_domain,
                "headers": STANDARD_HEADERS,
                "is_action_priority": True,
            })
            if len(candidates) >= MAX_DDGS_CANDIDATES:
                break

    print(f"[stage2_ddgs] {len(candidates)} match/action candidate(s) passed strict pre-filter")
    return candidates[:MAX_DDGS_CANDIDATES]


# ---------------------------------------------------------------------------
# Optional Verified Player Photo Cache (output/photo_cache/<slug>/)
# ---------------------------------------------------------------------------

def _cache_dir_for(subject_name: str) -> Path:
    return PHOTO_CACHE_DIR / _slugify(subject_name)


def load_cached_verified_photo(
    subject_name: str,
    used_photos: set[str] | None = None,
    *,
    action_only: bool = True,
) -> dict[str, Any] | None:
    if not subject_name.strip():
        return None
    used = used_photos or set()
    cdir = _cache_dir_for(subject_name)
    meta_path = cdir / "index.json"
    if not meta_path.exists():
        return None
    try:
        entries = json.loads(meta_path.read_text(encoding="utf-8"))
        valid = []
        for e in entries:
            if not (cdir / e["file"]).exists():
                continue
            norm_u = normalize_photo_url(str(e.get("source_url") or ""))
            if norm_u and norm_u in used:
                continue
            if action_only and not e.get("is_match_action", False):
                continue
            valid.append(e)
        if not valid:
            return None
        # Prefer match/action + highest action_score, then least-recently-used
        valid.sort(
            key=lambda e: (
                0 if e.get("is_match_action", False) else 1,
                -float(e.get("action_score", 0.0)),
                float(e.get("last_used", 0.0)),
            )
        )
        chosen = valid[0]
        chosen["last_used"] = time.time()
        meta_path.write_text(json.dumps(entries, indent=2, ensure_ascii=False), encoding="utf-8")
        return {
            **chosen,
            "path": cdir / chosen["file"],
            "photo_source": f"cache:{chosen.get('photo_source', 'verified')}",
        }
    except Exception as exc:
        print(f"[photo_cache] WARN: Could not read cache for '{subject_name}': {exc}", file=sys.stderr)
        return None


def save_verified_photo_to_cache(
    subject_name: str,
    image_bytes: bytes,
    mime_type: str,
    meta: dict[str, Any],
) -> Path | None:
    if not subject_name.strip():
        return None
    cdir = _cache_dir_for(subject_name)
    cdir.mkdir(parents=True, exist_ok=True)
    meta_path = cdir / "index.json"
    try:
        entries = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else []
    except Exception:
        entries = []

    norm_new = normalize_photo_url(str(meta.get("source_url") or ""))
    if any(normalize_photo_url(str(e.get("source_url") or "")) == norm_new for e in entries):
        return None
    if len(entries) >= MAX_CACHED_PER_PLAYER:
        # Evict oldest non-action portrait if we're adding a verified match/action photo
        if meta.get("is_match_action"):
            portrait_idxs = [i for i, e in enumerate(entries) if not e.get("is_match_action")]
            if portrait_idxs:
                victim = entries.pop(portrait_idxs[0])
                (cdir / victim["file"]).unlink(missing_ok=True)
            else:
                return None
        else:
            return None

    ext = ".png" if mime_type == "image/png" else (".webp" if mime_type == "image/webp" else ".jpg")
    filename = f"v{int(time.time())}_{random.randint(100,999)}{ext}"
    dest = cdir / filename
    dest.write_bytes(image_bytes)
    entries.append({
        "file": filename,
        "cached_at": time.time(),
        "last_used": time.time(),
        **meta,
    })
    meta_path.write_text(json.dumps(entries, indent=2, ensure_ascii=False), encoding="utf-8")
    return dest


# ---------------------------------------------------------------------------
# Strict Fresh-Only Serper Pipeline (match_update vs player_news)
# ---------------------------------------------------------------------------

def fetch_match_article_og_from_serper(
    teams: list[str],
    *,
    used_photos: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Run Serper /search (tbs='qdr:d') across trusted cricket news sites for match_update
    and extract clean og:image URLs from the top 3 matching articles.
    """
    api_key = (os.getenv("SERPER_API_KEY") or "").strip()
    if not api_key or len(teams) < 2:
        return []

    t_a, t_b = teams[0].strip(), teams[1].strip()
    q = f'("{t_a} vs {t_b}" OR "{t_b} vs {t_a}") {TRUSTED_MATCH_DOMAINS_QUERY}'
    headers = {"X-API-KEY": api_key, "Content-Type": "application/json"}
    try:
        resp = requests.post(
            "https://google.serper.dev/search",
            headers=headers,
            json={"q": q, "tbs": "qdr:d", "num": 5},
            timeout=15,
        )
        if not resp.ok:
            print(
                f"[match_serper_search] HTTP {resp.status_code}: {redact_secrets(resp.text, max_len=180)}",
                file=sys.stderr,
            )
            return []
        data = resp.json() if resp.content else {}
        organic = data.get("organic") if isinstance(data, dict) else []
        if not isinstance(organic, list):
            return []
    except Exception as exc:
        print(
            f"[match_serper_search] error ({type(exc).__name__}: {redact_secrets(exc, max_len=180)})",
            file=sys.stderr,
        )
        return []

    used = used_photos or set()
    candidates: list[dict[str, Any]] = []
    seen_img: set[str] = set()
    for hit in organic[:3]:
        link = str((hit or {}).get("link") or "").strip()
        if not link.startswith(("http://", "https://")):
            continue
        print(f"[match_serper_search] Checking article og:image: {link}")
        for og in fetch_article_og_candidates(link):
            url = og.get("url", "")
            if _is_dead_crawler_url(url):
                continue
            norm = normalize_photo_url(url)
            if not url or norm in seen_img or norm in used:
                continue
            seen_img.add(norm)
            candidates.append({**og, "source": "serper_article_og"})
    print(f"[match_serper_search] Query='{q}' -> {len(candidates)} og:image candidate(s) from top 3 articles")
    return candidates


def collect_serper_candidates(
    subject_name: str,
    *,
    headline: str = "",
    image_query: str = "",
    used_photos: set[str] | None = None,
    comp_ctx: dict[str, Any] | None = None,
    post_info: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Query Serper.dev /images strictly using clean entity-only queries and fresh tbs windows.

    - match_update : tbs='qdr:d' ONLY (NO undated fallback).
    - player_news  : tbs='qdr:w' (retry once with 'qdr:m' ONLY if 0 clean results).
    - Immediately drops dead crawler URLs (lookaside.instagram.com, lookaside.fbsbx.com,
      fbsbx.com, cdninstagram.com) BEFORE counting or downloading.
    - Never logs SERPER_API_KEY and scrubs all errors via redact_secrets().
    """
    api_key = (os.getenv("SERPER_API_KEY") or "").strip()
    if not api_key:
        print("[priority2_serper] SERPER_API_KEY not set; skipping Serper.dev image search.")
        return []

    ctx_info = comp_ctx or infer_competition_context(headline, image_query)
    p_info = post_info or classify_post_kind(headline, image_query, subject_name)
    post_kind = p_info.get("post_kind", "player_news")
    clean_query = _build_clean_entity_query(
        post_info=p_info,
        subject_name=subject_name,
        comp_ctx=ctx_info,
    )
    clean_subj = subject_name.strip()
    last_name = clean_subj.split()[-1].lower() if (post_kind == "player_news" and clean_subj) else ""
    used = used_photos or set()
    headers = {"X-API-KEY": api_key, "Content-Type": "application/json"}

    def _run_query(tbs_value: str) -> list[dict[str, Any]]:
        payload = {"q": clean_query, "tbs": tbs_value, "num": 10}
        try:
            resp = requests.post(
                "https://google.serper.dev/images",
                headers=headers,
                json=payload,
                timeout=15,
            )
            if not resp.ok:
                print(
                    f"[priority2_serper] {tbs_value} HTTP {resp.status_code}: "
                    f"{redact_secrets(resp.text, max_len=180)}",
                    file=sys.stderr,
                )
                return []
            data = resp.json() if resp.content else {}
            raw_images = data.get("images") if isinstance(data, dict) else []
            if not isinstance(raw_images, list):
                return []
        except Exception as exc:
            print(
                f"[priority2_serper] {tbs_value} error ({type(exc).__name__}: "
                f"{redact_secrets(exc, max_len=180)})",
                file=sys.stderr,
            )
            return []

        kept: list[dict[str, Any]] = []
        seen: set[str] = set()
        for r in raw_images:
            if not isinstance(r, dict):
                continue
            img_url = str(r.get("imageUrl") or "").strip()
            title = str(r.get("title") or "").strip()
            page_url = str(r.get("link") or "").strip()
            src_domain = str(r.get("domain") or r.get("source") or "").strip()
            try:
                w = int(r.get("imageWidth") or 0)
                h = int(r.get("imageHeight") or 0)
            except Exception:
                w, h = 0, 0

            if not img_url:
                continue
            dead_host = _is_dead_crawler_url(img_url)
            if dead_host:
                print(f"[priority2_serper] Pre-filter reject (dead crawler host '{dead_host}'): {img_url}")
                continue
            norm_u = normalize_photo_url(img_url)
            if norm_u in seen:
                continue
            if norm_u in used:
                print(f"[fetch_photo] Skip already-used photo (serper:{tbs_value}): {img_url}")
                continue
            if _is_junk_ddgs_candidate(title, img_url, page_url):
                print(f"[priority2_serper] Pre-filter reject (junk/stock): src={src_domain} title='{title[:55]}'")
                continue
            opp_hit = _has_opposite_league_keyword(title, img_url, page_url, ctx_info)
            if opp_hit:
                print(f"[priority2_serper] Pre-filter reject (opposite league/gender '{opp_hit}'): src={src_domain} title='{title[:55]}'")
                continue
            haystack = f"{title} {img_url} {page_url}".lower()
            if last_name and last_name not in haystack:
                print(f"[priority2_serper] Pre-filter reject (missing '{last_name}'): src={src_domain} title='{title[:55]}'")
                continue
            if w and w < 600:
                print(f"[priority2_serper] Pre-filter reject (small {w}x{h}): src={src_domain}")
                continue

            seen.add(norm_u)
            kept.append({
                "source": "serper",
                "url": img_url,
                "min_width": 600,
                "title": title,
                "serper_source": src_domain,
                "headers": STANDARD_HEADERS,
                "is_action_priority": True,
                "serper_bucket": tbs_value,
            })

        print(f"[priority2_serper] ({post_kind}) {tbs_value} query='{clean_query}' -> {len(kept)} clean candidate(s) (from {len(raw_images)} raw)")
        return kept

    if post_kind == "match_update":
        return _run_query("qdr:d")

    # player_news: qdr:w first, retry ONCE with qdr:m if 0 clean results
    results = _run_query("qdr:w")
    if not results:
        print("[priority2_serper] qdr:w returned 0 clean results; retrying once with qdr:m...")
        results = _run_query("qdr:m")
    return results


# ---------------------------------------------------------------------------
# End-to-End Strict Fresh Photo Selector (Zero old/random/gradient fallback)
# ---------------------------------------------------------------------------

def select_verified_background(
    *,
    subject_name: str,
    headline: str,
    image_query: str,
    temp_bg_path: Path,
    skip_cache: bool = False,
    article_url: str | None = None,
    rss_image: str | None = None,
    story_text: str = "",
) -> dict[str, Any]:
    """Select a FRESH, NEVER-REUSED, Gemini-verified background photo.

    Strict pipeline by post_kind (NO fallback to undated ddgs, wikimedia_commons,
    wikipedia_lead, old photo_cache, or blank gradient):
      - match_update:
          1. Clean source article og:image / rss_image
          2. Serper /search (qdr:d) across trusted cricket sites -> top 3 og:image
          3. Serper /images (qdr:d) with clean Team A vs Team B query
          -> Otherwise return skip_reason="no_fresh_photo"
      - player_news:
          1. Clean source article og:image / rss_image
          2. Serper /images (qdr:w, retry once qdr:m) with clean entity-only query
          -> Otherwise return skip_reason="no_fresh_photo"
    """
    comp_ctx = infer_competition_context(headline, f"{image_query} {story_text}")
    post_info = classify_post_kind(headline, story_text, subject_name)
    post_kind = post_info["post_kind"]
    comp_gender = comp_ctx.get("competition_gender")
    comp_league = str(comp_ctx.get("league_name") or "")
    print(
        f"[make_post] post_kind={post_kind} | teams={post_info.get('teams')} | "
        f"gender={comp_gender or 'any'} | league={comp_league or 'any'} | exclude={comp_ctx.get('exclude_terms') or []}"
    )

    used_photos = set(load_used_photos())
    if used_photos:
        print(f"[used_photos] Loaded {len(used_photos)} previously published photo URL(s) to exclude")

    def _filter_unused(cands: list[dict[str, Any]], label: str) -> list[dict[str, Any]]:
        kept: list[dict[str, Any]] = []
        for c in cands:
            u = str(c.get("url") or "")
            dead = _is_dead_crawler_url(u)
            if dead:
                print(f"[fetch_photo] Skip dead crawler host '{dead}' ({label}): {u}")
                continue
            norm = normalize_photo_url(u)
            if norm and norm in used_photos:
                print(f"[fetch_photo] Skip already-used photo ({label}): {u}")
                continue
            opp_hit = _has_opposite_league_keyword(str(c.get("title") or ""), u, "", comp_ctx)
            if opp_hit:
                print(f"[fetch_photo] Skip opposite league/gender '{opp_hit}' ({label}): {u}")
                continue
            kept.append(c)
        return kept

    best_clean_non_action: dict[str, Any] | None = None
    best_clean_non_action_bytes: tuple[bytes, str] | None = None

    def _try_candidates(candidates: list[dict[str, Any]], max_tries: int) -> dict[str, Any] | None:
        nonlocal best_clean_non_action, best_clean_non_action_bytes
        tries = 0
        for cand in candidates:
            if tries >= max_tries:
                break
            dl = _download_bytes_and_dims(
                cand["url"],
                headers=cand.get("headers", STANDARD_HEADERS),
                min_width=cand["min_width"],
                timeout=12,
            )
            if not dl:
                continue
            img_bytes, mime, w, h = dl
            tries += 1
            if cand["source"] == "serper":
                src_label = f"serper:{cand.get('serper_bucket', '')}:{cand.get('serper_source', '')}"
            else:
                src_label = cand["source"]

            ok, verdict = verify_candidate_with_vision(
                image_bytes=img_bytes,
                mime_type=mime,
                subject_name=subject_name or (post_info["teams"][0] if post_info["teams"] else ""),
                headline=headline,
                source_label=src_label,
                source_url=cand["url"],
                competition_gender=comp_gender,
                league_name=comp_league,
            )
            if not ok:
                continue

            meta = {
                "photo_source": cand["source"],
                "orig_source": src_label,
                "source_url": cand["url"],
                "dimensions": f"{w}x{h}",
                "what_is_pictured": verdict.get("what_is_pictured", ""),
                "confidence": verdict.get("confidence", 0.0),
                "is_match_action": bool(verdict.get("is_match_action", False)),
                "photo_style": str(verdict.get("photo_style", "other")),
                "action_score": float(verdict.get("action_score", 0.0)),
                "object_position": str(verdict.get("object_position") or "center 20%"),
                "face_box": verdict.get("face_box"),
                "apparent_gender": str(verdict.get("apparent_gender") or "unclear"),
                "apparent_league": str(verdict.get("apparent_league") or ""),
                "post_kind": post_kind,
                "skip_reason": None,
            }
            if meta["is_match_action"]:
                temp_bg_path.write_bytes(img_bytes)
                return {**meta, "path": temp_bg_path}

            if best_clean_non_action is None or meta["action_score"] > best_clean_non_action.get("action_score", 0.0):
                best_clean_non_action = meta
                best_clean_non_action_bytes = (img_bytes, mime)
        return None

    # ---- Step 1: Clean source article og:image / rss_image ----
    p1_candidates: list[dict[str, Any]] = []
    if rss_image and rss_image.strip().startswith(("http://", "https://")):
        raw_rss_img = rss_image.strip()
        if not _is_junk_ddgs_candidate("", raw_rss_img, "") and not raw_rss_img.lower().endswith(".svg"):
            p1_candidates.append({
                "source": "rss_media",
                "url": raw_rss_img,
                "min_width": 600,
                "title": "RSS media image",
                "headers": STANDARD_HEADERS,
                "is_action_priority": True,
            })
    if article_url:
        p1_candidates.extend(fetch_article_og_candidates(article_url))
    p1_candidates = _filter_unused(p1_candidates, "priority1_article_og")
    if p1_candidates:
        hit = _try_candidates(p1_candidates, max_tries=2)
        if hit:
            return hit

    # ---- Step 2 (match_update only): Serper /search qdr:d across trusted cricket sites -> og:image ----
    if post_kind == "match_update" and post_info.get("teams") and len(post_info["teams"]) >= 2:
        trusted_og = _filter_unused(
            fetch_match_article_og_from_serper(post_info["teams"], used_photos=used_photos),
            "serper_article_og",
        )
        if trusted_og:
            hit = _try_candidates(trusted_og, max_tries=3)
            if hit:
                return hit

    # ---- Step 3: Fresh Serper /images (qdr:d for match_update; qdr:w -> qdr:m for player_news) ----
    serper_cands = collect_serper_candidates(
        subject_name,
        headline=headline,
        image_query=image_query,
        used_photos=used_photos,
        comp_ctx=comp_ctx,
        post_info=post_info,
    )
    if serper_cands:
        hit = _try_candidates(serper_cands, max_tries=MAX_ACTION_VISION_TRIES)
        if hit:
            return hit

    # Allow a verified fresh non-action photo ONLY from the fresh sources above (P1/trusted_og/fresh Serper)
    if best_clean_non_action is not None and best_clean_non_action_bytes is not None:
        print(
            f"[make_post] Using verified fresh non-action photo "
            f"({best_clean_non_action['photo_source']}, style={best_clean_non_action['photo_style']})"
        )
        temp_bg_path.write_bytes(best_clean_non_action_bytes[0])
        return {**best_clean_non_action, "path": temp_bg_path}

    # STRICT NO-FALLBACK: Never fall back to undated ddgs, wikimedia_commons, wikipedia_lead, or gradient!
    print(f"[make_post] No fresh verified photo found for {post_kind}; skipping (no undated/wiki/gradient fallback).")
    return {
        "path": None,
        "photo_source": "none",
        "source_url": "",
        "dimensions": "0x0",
        "what_is_pictured": "none_verified",
        "confidence": 0.0,
        "is_match_action": False,
        "photo_style": "none",
        "action_score": 0.0,
        "object_position": "center 20%",
        "face_box": None,
        "post_kind": post_kind,
        "skip_reason": "no_fresh_photo",
    }


def find_playwright_executable() -> str | None:
    cache_root = Path.home() / ".cache" / "hyperframes" / "chrome"
    if cache_root.exists():
        matches = list(cache_root.glob("**/chrome-headless-shell.exe")) + list(cache_root.glob("**/chrome.exe"))
        if matches:
            return str(matches[0])
    return None


def render_post_png(
    *,
    tag: str,
    headline: str,
    subheadline: str,
    credit: str,
    bg_path: Path | None,
    output_png: Path,
    object_position: str = "center 20%",
) -> None:
    from playwright.sync_api import sync_playwright

    template_html = TEMPLATE_PATH.read_text(encoding="utf-8")
    theme_uri = (ROOT_DIR / "brand" / "theme.css").resolve().as_uri()
    logo_uri = (ROOT_DIR / "brand" / "logo.png").resolve().as_uri()
    handle = os.getenv("BRAND_HANDLE", "@cricketcodes").strip() or "@cricketcodes"

    rendered = template_html.replace("../brand/theme.css", theme_uri)
    rendered = rendered.replace("../brand/logo.png", logo_uri)
    rendered = rendered.replace(
        '<span id="post-tag">BREAKING CRICKET</span>',
        f'<span id="post-tag">{html.escape(tag.upper())}</span>',
    )
    rendered = rendered.replace(
        '<h1 id="post-headline" class="post-headline">HEADLINE</h1>',
        f'<h1 id="post-headline" class="post-headline">{html.escape(headline)}</h1>',
    )
    rendered = rendered.replace(
        '<p id="post-subheadline" class="post-subheadline">Subheadline summary goes here.</p>',
        f'<p id="post-subheadline" class="post-subheadline">{html.escape(subheadline)}</p>',
    )
    rendered = rendered.replace(
        '<div id="credit-badge" class="credit-badge">Credit: Source</div>',
        f'<div id="credit-badge" class="credit-badge">Credit: {html.escape(credit)}</div>',
    )
    rendered = rendered.replace(
        '<div id="handle-tag" class="handle-tag">@CRICKETPULSE.IG</div>',
        f'<div id="handle-tag" class="handle-tag">{html.escape(handle.upper())}</div>',
    )
    if bg_path and bg_path.exists():
        bg_uri = bg_path.resolve().as_uri()
        safe_pos, _, _ = _compute_safe_object_position(object_position, None)
        rendered = rendered.replace(
            '<img id="bg-image" class="post-bg-image" src="" alt="" style="display:none;" />',
            f'<img id="bg-image" class="post-bg-image" src="{bg_uri}" alt="Cricket background" style="object-position: {html.escape(safe_pos)};" />',
        )

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".html", prefix="_post_render_", dir=OUTPUT_DIR, delete=False, encoding="utf-8"
    ) as tf:
        tf.write(rendered)
        temp_html = Path(tf.name)

    output_png.parent.mkdir(parents=True, exist_ok=True)
    fallback_exe = find_playwright_executable()

    try:
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch()
            except Exception:
                if not fallback_exe:
                    raise
                print(f"[make_post] Using cached browser: {fallback_exe}")
                browser = p.chromium.launch(executable_path=fallback_exe)
            page = browser.new_page(viewport={"width": 1080, "height": 1350}, device_scale_factor=1)
            page.goto(temp_html.resolve().as_uri(), wait_until="networkidle", timeout=30_000)
            page.wait_for_timeout(400)
            page.screenshot(path=str(output_png), full_page=False)
            browser.close()
    finally:
        temp_html.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Create a branded 1080x1350 cricket Instagram post with verified photos.")
    parser.add_argument("--clusters", type=Path, default=DEFAULT_CLUSTERS, help="Path to news_clusters.json.")
    parser.add_argument("--text", type=str, default=None, help="Manual story text override.")
    parser.add_argument("--source", type=str, default=None, help="Source credit name or handle.")
    parser.add_argument("--source-type", choices=["auto", "ig", "web", "rss", "x"], default="auto", help="Source type for canonical credit formatting.")
    parser.add_argument("--source-image", type=str, default=None, help="Source IG image URL/path for Vision OCR ONLY.")
    parser.add_argument("--article-url", type=str, default=None, help="Optional source article URL to extract a clean og:image match photo.")
    parser.add_argument("--rss-image", type=str, default=None, help="Optional RSS <media:content> / <enclosure> image URL.")
    parser.add_argument("--subject", type=str, default=None, help="Optional explicit subject_name override.")
    parser.add_argument("--headline", type=str, default=None, help="Optional explicit headline override.")
    parser.add_argument("--skip-cache", action="store_true", help="Bypass output/photo_cache and fetch fresh.")
    parser.add_argument("--output", type=Path, default=DEFAULT_PNG, help="Output PNG path.")
    parser.add_argument("--caption-out", type=Path, default=DEFAULT_CAPTION, help="Output caption txt path.")
    args = parser.parse_args()

    story_text, raw_source_name = load_story_input(args.clusters, args.text, args.source)
    source_name = format_source_credit(args.source_type, raw_source_name)
    print(f"[make_post] Formatted source credit ({args.source_type}): {source_name}")
    img_bytes, img_mime = load_source_image_for_vision(args.source_image)

    if args.subject and args.headline:
        copy = {
            "extracted_image_text": "",
            "subject_name": args.subject,
            "tag": "BREAKING CRICKET",
            "headline": args.headline,
            "subheadline": story_text[:140],
            "image_query": f"{args.subject} cricket",
            "caption": f"{args.headline}\n\n{story_text}\n\nSource: {source_name}",
        }
    else:
        print(f"[make_post] Generating post copy for source: {source_name}")
        copy = generate_post_copy(story_text, source_name, image_bytes=img_bytes, image_mime_type=img_mime)

    if bool(copy.get("skip", False)):
        s_reason = str(copy.get("skip_reason") or "insufficient_source_facts").strip()
        print(f"[make_post] SKIP_REASON=insufficient_source_facts ({s_reason})")
        meta_payload = {
            "subject_name": str(copy.get("subject_name") or ""),
            "headline": str(copy.get("headline") or ""),
            "photo_source": "none",
            "skip_reason": "insufficient_source_facts",
            "skip_detail": s_reason,
            "source_url": "",
        }
        print(f"[make_post] POST_META_JSON={json.dumps(meta_payload, ensure_ascii=False)}")
        sidecar_path = args.output.with_suffix(".meta.json")
        sidecar_path.parent.mkdir(parents=True, exist_ok=True)
        sidecar_path.write_text(json.dumps(meta_payload, indent=2, ensure_ascii=False), encoding="utf-8")
        return 0

    if copy.get("extracted_image_text"):
        print(f"[make_post] Vision extracted text: {copy['extracted_image_text']}")
    subject_name = str(args.subject or copy.get("subject_name") or "").strip()
    headline = str(args.headline or copy.get("headline") or "CRICKET UPDATE").strip()
    image_query = str(copy.get("image_query") or f"{subject_name} cricket").strip()

    print(f"[make_post] Subject: {subject_name or 'N/A'} | Headline: {headline}")
    print(f"[make_post] Image query: {image_query}")

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(suffix=".jpg", prefix="_post_bg_", dir=OUTPUT_DIR, delete=False) as tf:
        temp_bg = Path(tf.name)

    try:
        selected = select_verified_background(
            subject_name=subject_name,
            headline=headline,
            image_query=image_query,
            temp_bg_path=temp_bg,
            skip_cache=args.skip_cache,
            article_url=args.article_url,
            rss_image=args.rss_image,
            story_text=story_text,
        )
        skip_reason = selected.get("skip_reason")
        photo_source = selected["photo_source"]
        if skip_reason == "no_fresh_photo" or not selected.get("path"):
            print(f"[make_post] PHOTO_SOURCE={photo_source}")
            print(f"[make_post] SKIP_REASON=no_fresh_photo")
            meta_payload = {
                "subject_name": subject_name,
                "headline": headline,
                "post_kind": selected.get("post_kind", ""),
                "photo_source": "none",
                "skip_reason": "no_fresh_photo",
                "source_url": "",
            }
            print(f"[make_post] POST_META_JSON={json.dumps(meta_payload, ensure_ascii=False)}")
            sidecar_path = args.output.with_suffix(".meta.json")
            sidecar_path.parent.mkdir(parents=True, exist_ok=True)
            sidecar_path.write_text(json.dumps(meta_payload, indent=2, ensure_ascii=False), encoding="utf-8")
            return 0

        what_pictured = str(selected.get("what_is_pictured") or "").strip()
        raw_alt = str(copy.get("alt_text") or "").strip()
        if what_pictured and what_pictured != "none_verified":
            combined_alt = f"{what_pictured}. {raw_alt}" if raw_alt else f"{what_pictured}. {headline}."
        else:
            combined_alt = raw_alt or f"{subject_name} cricket update: {headline}."
        try:
            from pipeline.publish_ig import lookup_location_id, sanitize_alt_text
        except ImportError:
            from publish_ig import lookup_location_id, sanitize_alt_text
        final_alt = sanitize_alt_text(combined_alt)
        venue_hint = copy.get("venue_hint")
        location_id = lookup_location_id(venue_hint) if venue_hint else None

        print(f"[make_post] PHOTO_SOURCE={photo_source}")
        meta_payload = {
            "subject_name": subject_name,
            "headline": headline,
            "extracted_image_text": str(copy.get("extracted_image_text") or ""),
            "photo_source": photo_source,
            "source_url": selected.get("source_url", ""),
            "dimensions": selected.get("dimensions", ""),
            "what_is_pictured": what_pictured,
            "confidence": selected.get("confidence", 0.0),
            "is_match_action": bool(selected.get("is_match_action", False)),
            "photo_style": str(selected.get("photo_style", "")),
            "action_score": float(selected.get("action_score", 0.0)),
            "object_position": str(selected.get("object_position") or "center 20%"),
            "face_box": selected.get("face_box"),
            "apparent_gender": str(selected.get("apparent_gender") or ""),
            "apparent_league": str(selected.get("apparent_league") or ""),
            "image_query": image_query,
            "alt_text": final_alt,
            "poll_question_options": copy.get("poll_question_options"),
            "venue_hint": venue_hint,
            "location_id": location_id,
        }
        print(f"[make_post] POST_META_JSON={json.dumps(meta_payload, ensure_ascii=False)}")

        render_post_png(
            tag=str(copy.get("tag") or "BREAKING CRICKET"),
            headline=headline,
            subheadline=str(copy.get("subheadline") or ""),
            credit=source_name,
            bg_path=selected.get("path"),
            output_png=args.output,
            object_position=str(selected.get("object_position") or "center 20%"),
        )
    finally:
        temp_bg.unlink(missing_ok=True)

    args.caption_out.parent.mkdir(parents=True, exist_ok=True)
    args.caption_out.write_text(copy["caption"], encoding="utf-8")

    sidecar_path = args.output.with_suffix(".meta.json")
    sidecar_path.write_text(json.dumps(meta_payload, indent=2, ensure_ascii=False), encoding="utf-8")

    print(f"[make_post] Saved post image  -> {args.output}")
    print(f"[make_post] Saved caption txt -> {args.caption_out}")
    print(f"[make_post] Saved metadata    -> {sidecar_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
