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
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.parse import quote

import requests
from dotenv import load_dotenv
from PIL import Image

ROOT_DIR = Path(__file__).resolve().parent.parent
OUTPUT_DIR = ROOT_DIR / "output"
TEMPLATE_PATH = ROOT_DIR / "templates" / "post_card.html"
BACKGROUNDS_DIR = ROOT_DIR / "assets" / "backgrounds"
PHOTO_CACHE_DIR = OUTPUT_DIR / "photo_cache"
DEFAULT_CLUSTERS = OUTPUT_DIR / "news_clusters.json"
DEFAULT_PNG = OUTPUT_DIR / "post.png"
DEFAULT_CAPTION = OUTPUT_DIR / "post_caption.txt"

load_dotenv(ROOT_DIR / ".env")

try:
    from pipeline.llm_client import call_llm_json
except ImportError:
    from llm_client import call_llm_json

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
MAX_WIKI_CANDIDATES = 4
MAX_DDGS_CANDIDATES = 5
MAX_CACHED_PER_PLAYER = 5
VISION_MIN_CONFIDENCE = 0.80


def _slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", (name or "unknown").lower()).strip("_") or "unknown"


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

CAPTION RULES (CRITICAL):
- Line 1 (<= 125 chars, shown before ...more): punchy news hook front-loading the primary searchable entity (player, team, or series + key stat/event). NO filler openers like "Breaking update:", "Huge news:", or emoji walls.
- Lines 2-3: crisp 1-2 sentence factual context/stat that adds genuine editorial value using natural cricket search terms.
- Engagement / Send trigger line: ONE natural debate, prediction, or "Send this to a friend who..." question (never like-bait like "Double tap" or "Like if you agree"). If poll_question_options is non-null, this question MUST directly match those poll options (Meta polls have no separate question field).
- Blank line + EXACTLY 5 targeted hashtags MAX: 1 series/match tag, 2 player/team tags, 1 cricket niche tag, and #CricketCodes (no hyphens/punctuation inside tags).
- End with exact final line: Source: {source_name}

Return JSON ONLY with exact keys:
{{
  "extracted_image_text": "exact text read from the attached source image (empty string if no image)",
  "subject_name": "exact full name of the primary player/person featured (e.g. 'Ollie Pope')",
  "tag": "2-word broadcast badge e.g. TEST CRICKET",
  "headline": "punchy uppercase-ready headline explicitly naming subject_name, MAX 10 words",
  "subheadline": "1 crisp factual sentence (12-24 words)",
  "image_query": "clean photo search query (e.g. 'Ollie Pope England cricket')",
  "alt_text": "80-220 chars plain-English factual match/story context ONLY (zero hashtags; NEVER invent visual actions like 'batting' or 'bowling' — our verified Vision description is prepended automatically)",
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
    credit_line = f"Source: {source_name}"
    if not caption.endswith(credit_line):
        caption = f"{caption}\n\n{credit_line}".strip()
    data["caption"] = sanitize_caption(caption)
    data["alt_text"] = sanitize_alt_text(data.get("alt_text"))
    return data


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
) -> tuple[bool, dict[str, Any]]:
    """Strict Gemini Vision gate — returns (accepted, verdict_dict)."""
    system_prompt = "You are a strict cricket photo editor. Return valid JSON ONLY."
    user_prompt = (
        f"You are a strict cricket photo editor. Subject expected: '{subject_name}'. "
        f"Story headline: '{headline}'. Look closely at this image and respond in strict JSON: "
        '{"is_real_photo": bool, "matches_cricket_context": bool, '
        '"matches_subject_name_or_team": bool, "has_unrelated_object": bool, '
        '"has_heavy_watermark_or_text": bool, "confidence": 0.0-1.0, '
        '"what_is_pictured": "short description"}. '
        "Mark has_unrelated_object=true for food, dance, costumes, memes, cartoons, "
        "unrelated celebrities, logos, or diagrams. Mark matches_subject_name_or_team=false "
        "if it clearly shows a different person/sport/object."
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
            f"[verify_photo] REJECT ({source_label}) Gemini Vision error: {exc} | url={source_url}",
            file=sys.stderr,
        )
        return False, {"what_is_pictured": f"vision_error: {exc}", "confidence": 0.0}

    is_real = bool(verdict.get("is_real_photo", False))
    cricket_ok = bool(verdict.get("matches_cricket_context", False))
    subject_ok = bool(verdict.get("matches_subject_name_or_team", False))
    unrelated = bool(verdict.get("has_unrelated_object", True))
    watermarked = bool(verdict.get("has_heavy_watermark_or_text", True))
    try:
        conf = float(verdict.get("confidence", 0.0))
    except Exception:
        conf = 0.0
    desc = str(verdict.get("what_is_pictured", "")).strip()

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
    if conf < VISION_MIN_CONFIDENCE:
        reasons.append(f"low_confidence({conf:.2f}<{VISION_MIN_CONFIDENCE:.2f})")

    accepted = len(reasons) == 0
    if accepted:
        print(
            f"[verify_photo] ACCEPT ({source_label}) conf={conf:.2f} | "
            f"pictured='{desc}' | url={source_url}"
        )
    else:
        print(
            f"[verify_photo] REJECT ({source_label}) reasons={','.join(reasons)} | "
            f"conf={conf:.2f} | pictured='{desc}' | url={source_url}"
        )
    return accepted, {
        **verdict,
        "confidence": conf,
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
        if "svg" in ctype or url.lower().endswith(".svg"):
            print(f"[fetch_photo] Skip SVG: {url}")
            return None
        with Image.open(BytesIO(resp.content)) as img:
            fmt = (img.format or "JPEG").upper()
            if fmt not in {"JPEG", "JPG", "PNG", "WEBP"}:
                print(f"[fetch_photo] Skip unsupported format '{fmt}': {url}")
                return None
            w, h = img.size
            if w < min_width:
                print(f"[fetch_photo] Skip narrow image ({w}x{h} < {min_width}px): {url}")
                return None
            mime = "image/png" if fmt == "PNG" else ("image/webp" if fmt == "WEBP" else "image/jpeg")
        return resp.content, mime, w, h
    except Exception as exc:
        print(f"[fetch_photo] Download error ({type(exc).__name__}: {exc}): {url}", file=sys.stderr)
        return None


# ---------------------------------------------------------------------------
# Stage 1: Exact Wikipedia REST Summary + PageImages + Wikimedia Commons
# ---------------------------------------------------------------------------

def _is_cricket_wiki_page(data: dict[str, Any]) -> bool:
    if data.get("type") == "disambiguation":
        return False
    text = f"{data.get('description', '')} {data.get('extract', '')}".lower()
    return any(k in text for k in ("cricket", "cricketer", "batter", "batsman", "bowler", "sport"))


def _wiki_url_ok(url: str) -> bool:
    lower = url.lower()
    return not any(k in lower for k in WIKI_SKIP_KEYWORDS)


def collect_wikimedia_candidates(subject_name: str) -> list[dict[str, Any]]:
    """Collect verified-page candidates from Wikipedia Summary/PageImages + Commons Category."""
    clean = subject_name.strip()
    if not clean:
        return []

    candidates: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    def _add(source: str, url: str, min_w: int, title: str = "") -> None:
        if not url or url in seen_urls or not _wiki_url_ok(url):
            return
        seen_urls.add(url)
        candidates.append({"source": source, "url": url, "min_width": min_w, "title": title})

    # 1a. Wikipedia REST page summary
    for title in (clean, f"{clean} (cricketer)"):
        try:
            encoded = quote(title.replace(" ", "_"), safe="")
            resp = requests.get(
                f"https://en.wikipedia.org/api/rest_v1/page/summary/{encoded}",
                headers=WIKI_HEADERS,
                timeout=12,
            )
            if resp.status_code != 200:
                print(f"[stage1_wiki] REST summary HTTP {resp.status_code} for '{title}'")
                continue
            data = resp.json()
            if not _is_cricket_wiki_page(data):
                print(f"[stage1_wiki] Skip non-cricket/disambiguation page: '{title}' (type={data.get('type')})")
                continue
            orig = (data.get("originalimage") or {}).get("source")
            thumb = (data.get("thumbnail") or {}).get("source")
            if orig:
                _add("wikipedia", orig, MIN_WIKI_SUMMARY_WIDTH, data.get("title", title))
            elif thumb:
                _add("wikipedia", thumb, MIN_WIKI_SUMMARY_WIDTH, data.get("title", title))
            # Also query pageimages for a crisp 1200px thumbnail if summary was smaller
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
                        _add("wikipedia", pi_thumb, MIN_WIKI_SUMMARY_WIDTH, page.get("title", title))
                    if pi_orig:
                        _add("wikipedia", pi_orig, MIN_WIKI_SUMMARY_WIDTH, page.get("title", title))
            if candidates:
                break
        except Exception as exc:
            print(f"[stage1_wiki] REST summary error for '{title}': {exc}", file=sys.stderr)

    # 1b. Wikimedia Commons category photos (>= 600px wide, JPEG/PNG)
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
                "gcmlimit": 15,
                "prop": "imageinfo",
                "iiprop": "url|size|mime",
                "format": "json",
            },
            timeout=15,
        )
        if resp.status_code != 200:
            print(f"[stage1_commons] Category HTTP {resp.status_code} for 'Category:{clean}'")
        else:
            pages = list(((resp.json().get("query") or {}).get("pages") or {}).values())
            commons_hits: list[dict[str, Any]] = []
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
                    commons_hits.append({"title": pg_title, "url": url, "w": w, "h": h})
            # Prefer portrait/square/4:5-friendly shots first, up to 5
            commons_hits.sort(key=lambda c: abs((c["w"] / max(1, c["h"])) - 0.85))
            for hit in commons_hits[:5]:
                _add("wikimedia_commons", hit["url"], MIN_COMMONS_WIDTH, hit["title"])
    except Exception as exc:
        print(f"[stage1_commons] Category lookup error for '{clean}': {exc}", file=sys.stderr)

    print(f"[stage1] Collected {len(candidates)} Wikipedia/Commons candidate(s) for '{clean}'")
    return candidates[:MAX_WIKI_CANDIDATES]


# ---------------------------------------------------------------------------
# Stage 2: Strictly Filtered ddgs Image Search (Fallback Only)
# ---------------------------------------------------------------------------

def _is_junk_ddgs_candidate(title: str, image_url: str, page_url: str) -> bool:
    blob = f"{title} {image_url} {page_url}".lower()
    return any(bad in blob for bad in JUNK_URL_KEYWORDS)


def collect_ddgs_candidates(subject_name: str, query_fallback: str = "") -> list[dict[str, Any]]:
    clean_subj = subject_name.strip()
    search_query = f"{clean_subj} cricket player match" if clean_subj else f"{query_fallback} cricket"
    last_name = clean_subj.split()[-1].lower() if clean_subj else ""

    try:
        from ddgs import DDGS
    except ImportError:
        print("[stage2_ddgs] WARN: ddgs not installed; skipping.", file=sys.stderr)
        return []

    raw_results: list[dict[str, Any]] = []
    # Test backend='duckduckgo' first as requested; note ddgs 9.16.1+primp 2.0.2 may hit malformed headers
    for backend in ("duckduckgo", "auto"):
        try:
            with DDGS(timeout=10) as ddgs:
                raw_results = list(
                    ddgs.images(
                        query=search_query,
                        type_image="photo",
                        safesearch="moderate",
                        size="Large",
                        max_results=15,
                        backend=backend,
                    )
                )
            if raw_results:
                print(f"[stage2_ddgs] Got {len(raw_results)} raw results using backend='{backend}'")
                break
        except Exception as exc:
            print(f"[stage2_ddgs] backend='{backend}' failed ({type(exc).__name__}: {exc})", file=sys.stderr)

    candidates: list[dict[str, Any]] = []
    for r in raw_results:
        title = str(r.get("title") or "")
        img_url = str(r.get("image") or "")
        page_url = str(r.get("url") or "")
        src_domain = str(r.get("source") or "")
        w = int(r.get("width") or 0)
        h = int(r.get("height") or 0)

        if not img_url:
            continue
        if _is_junk_ddgs_candidate(title, img_url, page_url):
            print(f"[stage2_ddgs] Pre-filter reject (junk/stock): src={src_domain} title='{title[:55]}'")
            continue
        haystack = f"{title} {img_url} {page_url}".lower()
        if last_name and last_name not in haystack:
            print(f"[stage2_ddgs] Pre-filter reject (missing '{last_name}'): src={src_domain} title='{title[:55]}'")
            continue
        if w and w < 600:
            print(f"[stage2_ddgs] Pre-filter reject (small {w}x{h}): src={src_domain}")
            continue

        candidates.append({
            "source": "ddgs",
            "url": img_url,
            "min_width": 600,
            "title": title,
            "ddgs_source": src_domain,
        })

    print(f"[stage2_ddgs] {len(candidates)} candidate(s) passed strict pre-filter for '{search_query}'")
    return candidates[:MAX_DDGS_CANDIDATES]


# ---------------------------------------------------------------------------
# Optional Verified Player Photo Cache (output/photo_cache/<slug>/)
# ---------------------------------------------------------------------------

def _cache_dir_for(subject_name: str) -> Path:
    return PHOTO_CACHE_DIR / _slugify(subject_name)


def load_cached_verified_photo(subject_name: str) -> dict[str, Any] | None:
    if not subject_name.strip():
        return None
    cdir = _cache_dir_for(subject_name)
    meta_path = cdir / "index.json"
    if not meta_path.exists():
        return None
    try:
        entries = json.loads(meta_path.read_text(encoding="utf-8"))
        valid = [e for e in entries if (cdir / e["file"]).exists()]
        if not valid:
            return None
        # Pick least-recently-used verified frame so repeat stories vary visually
        valid.sort(key=lambda e: float(e.get("last_used", 0.0)))
        chosen = valid[0]
        chosen["last_used"] = time.time()
        meta_path.write_text(json.dumps(valid, indent=2, ensure_ascii=False), encoding="utf-8")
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

    # Avoid caching duplicate URLs
    if any(e.get("source_url") == meta.get("source_url") for e in entries):
        return None
    if len(entries) >= MAX_CACHED_PER_PLAYER:
        return None

    ext = ".png" if mime_type == "image/png" else (".webp" if mime_type == "image/webp" else ".jpg")
    filename = f"v{len(entries) + 1}_{int(time.time())}{ext}"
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
# End-to-End Verified Photo Selector
# ---------------------------------------------------------------------------

def select_verified_background(
    *,
    subject_name: str,
    headline: str,
    image_query: str,
    temp_bg_path: Path,
    skip_cache: bool = False,
) -> dict[str, Any]:
    """Run Stage 0 (verified cache) -> Stage 1 (Wiki/Commons) -> Stage 2 (ddgs),
    requiring Stage 3 Gemini Vision approval on EVERY uncached candidate.
    """
    if not skip_cache:
        cached = load_cached_verified_photo(subject_name)
        if cached:
            print(
                f"[make_post] Using Gemini-verified cached photo for '{subject_name}': "
                f"{cached['file']} (orig={cached.get('orig_source') or cached['photo_source']})"
            )
            return cached

    wiki_candidates = collect_wikimedia_candidates(subject_name)
    ddgs_candidates = [] if len(wiki_candidates) >= MAX_WIKI_CANDIDATES else None

    for stage_name, candidates in [("stage1", wiki_candidates)]:
        for cand in candidates:
            dl = _download_bytes_and_dims(
                cand["url"],
                headers=WIKI_HEADERS,
                min_width=cand["min_width"],
                timeout=15,
            )
            if not dl:
                continue
            img_bytes, mime, w, h = dl
            ok, verdict = verify_candidate_with_vision(
                image_bytes=img_bytes,
                mime_type=mime,
                subject_name=subject_name,
                headline=headline,
                source_label=cand["source"],
                source_url=cand["url"],
            )
            if ok:
                temp_bg_path.write_bytes(img_bytes)
                meta = {
                    "photo_source": cand["source"],
                    "orig_source": cand["source"],
                    "source_url": cand["url"],
                    "dimensions": f"{w}x{h}",
                    "what_is_pictured": verdict.get("what_is_pictured", ""),
                    "confidence": verdict.get("confidence", 0.0),
                }
                save_verified_photo_to_cache(subject_name, img_bytes, mime, meta)
                return {**meta, "path": temp_bg_path}

    # Stage 2 fallback: strictly filtered ddgs
    if ddgs_candidates is None:
        ddgs_candidates = collect_ddgs_candidates(subject_name, image_query)
    for cand in ddgs_candidates:
        dl = _download_bytes_and_dims(
            cand["url"],
            headers=STANDARD_HEADERS,
            min_width=cand["min_width"],
            timeout=10,
        )
        if not dl:
            continue
        img_bytes, mime, w, h = dl
        ok, verdict = verify_candidate_with_vision(
            image_bytes=img_bytes,
            mime_type=mime,
            subject_name=subject_name,
            headline=headline,
            source_label=f"ddgs:{cand.get('ddgs_source', '')}",
            source_url=cand["url"],
        )
        if ok:
            temp_bg_path.write_bytes(img_bytes)
            meta = {
                "photo_source": "ddgs",
                "orig_source": f"ddgs:{cand.get('ddgs_source', '')}",
                "source_url": cand["url"],
                "dimensions": f"{w}x{h}",
                "what_is_pictured": verdict.get("what_is_pictured", ""),
                "confidence": verdict.get("confidence", 0.0),
            }
            save_verified_photo_to_cache(subject_name, img_bytes, mime, meta)
            return {**meta, "path": temp_bg_path}

    print("[make_post] WARN: No candidate passed Gemini Vision verification; falling back to gradient.")
    return {
        "path": None,
        "photo_source": "gradient",
        "source_url": "",
        "dimensions": "0x0",
        "what_is_pictured": "none_verified",
        "confidence": 0.0,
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
        rendered = rendered.replace(
            '<img id="bg-image" class="post-bg-image" src="" alt="" style="display:none;" />',
            f'<img id="bg-image" class="post-bg-image" src="{bg_uri}" alt="Cricket background" />',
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
    parser.add_argument("--source", type=str, default=None, help="Source credit name.")
    parser.add_argument("--source-image", type=str, default=None, help="Source IG image URL/path for Vision OCR ONLY.")
    parser.add_argument("--subject", type=str, default=None, help="Optional explicit subject_name override.")
    parser.add_argument("--headline", type=str, default=None, help="Optional explicit headline override.")
    parser.add_argument("--skip-cache", action="store_true", help="Bypass output/photo_cache and fetch fresh.")
    parser.add_argument("--output", type=Path, default=DEFAULT_PNG, help="Output PNG path.")
    parser.add_argument("--caption-out", type=Path, default=DEFAULT_CAPTION, help="Output caption txt path.")
    args = parser.parse_args()

    story_text, source_name = load_story_input(args.clusters, args.text, args.source)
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
        )
        photo_source = selected["photo_source"]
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
