"""Automatic Telegram channel teaser cross-poster for @cricketcodes.

Drives Telegram subscribers to live Instagram posts and Reels WITHOUT posting
full Reel videos inside Telegram:
  - Reels: sendPhoto (crisp cover/thumbnail JPEG, <= 10 MB) + 1-line cliffhanger
           hook (<= 220 chars) + inline URL button:
           [{"text": "Watch Full Reel on Instagram", "url": permalink, "style": "danger"}]
  - Posts: sendPhoto with rendered post image (<= 10 MB, TELEGRAM_SEND_POST_IMAGE=true
           by default; falls back to sendMessage ONLY if missing/invalid or upload fails)
           + inline URL button:
           [{"text": "Full Breakdown on Instagram", "url": permalink, "style": "primary"}]

Safety & resilience:
  - Never fails the main GitHub Actions job on unset env vars or Telegram errors (exits 0).
  - Scrubs TELEGRAM_BOT_TOKEN from ALL URLs/errors/logs via redact_secrets().
  - TELEGRAM_MAX_DAILY_ALERTS defaults to 0 (unlimited; explicit >0 caps rolling 24h).
  - Strictly caps sendPhoto captions <= 1,024 chars and sendMessage <= 4,096 chars.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests
from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parent.parent
PUBLISH_LOG_PATH = ROOT_DIR / "output" / "publish_log.jsonl"
DEFAULT_PROFILE_URL = "https://www.instagram.com/cricketcodes/"

MAX_PHOTO_BYTES = 10 * 1024 * 1024
MAX_PHOTO_CAPTION_CHARS = 1024
MAX_MESSAGE_CHARS = 4096
MAX_REEL_HOOK_CHARS = 220

load_dotenv(ROOT_DIR / ".env")

try:
    from pipeline.security import redact_secrets
except ImportError:
    from security import redact_secrets


def _env_bool(name: str, default: bool) -> bool:
    raw = (os.getenv(name) or "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _scrub(text: object, token: str = "") -> str:
    s = redact_secrets(text, max_len=200)
    if token and token in s:
        s = s.replace(token, "[REDACTED]")
    return s


def _truncate(text: str, limit: int, *, preserve_newlines: bool = False) -> str:
    """Truncate cleanly on a sentence or word boundary ending in '…' (never mid-word)."""
    raw = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    if preserve_newlines:
        paragraphs = [re.sub(r"[ \t]+", " ", p).strip() for p in re.split(r"\n{2,}", raw)]
        cleaned = "\n\n".join(p for p in paragraphs if p)
    else:
        cleaned = re.sub(r"\s+", " ", raw).strip()

    if len(cleaned) <= limit:
        return cleaned
    if limit <= 1:
        return cleaned[:limit]

    budget = limit - 1
    chunk = cleaned[:budget]

    # Prefer cutting at the end of a full sentence when reasonably close to limit
    min_sentence_cut = int(budget * 0.55)
    sent_matches = list(re.finditer(r"[.!?](?:\s|$)", chunk))
    if sent_matches:
        last_sent_end = sent_matches[-1].start() + 1
        if last_sent_end >= min_sentence_cut:
            return chunk[:last_sent_end].rstrip() + "…"

    # Otherwise cut cleanly at the last whitespace boundary (never mid-word)
    ws_match = list(re.finditer(r"\s+", chunk))
    if ws_match:
        cut_pos = ws_match[-1].start()
        if cut_pos > 0:
            candidate = chunk[:cut_pos].rstrip(" ,;:-—–•")
            if candidate:
                return candidate + "…"

    return chunk.rstrip() + "…"


def _is_duplicate_summary(headline: str, context: str) -> bool:
    """Return True if summary/context merely duplicates the headline."""
    norm_hl = re.sub(r"[^a-z0-9]+", " ", (headline or "").lower()).strip()
    norm_ctx = re.sub(r"[^a-z0-9]+", " ", (context or "").lower()).strip()
    if not norm_ctx:
        return True
    if norm_ctx == norm_hl or norm_ctx in norm_hl or norm_hl in norm_ctx and len(norm_ctx) <= len(norm_hl) + 12:
        return True
    hl_words = [w for w in norm_hl.split() if len(w) > 2]
    ctx_words = [w for w in norm_ctx.split() if len(w) > 2]
    if hl_words and ctx_words:
        overlap = len(set(hl_words) & set(ctx_words)) / min(len(set(hl_words)), len(set(ctx_words)))
        if overlap >= 0.85 and len(ctx_words) <= len(hl_words) + 4:
            return True
    return False


def _count_daily_telegram_alerts(log_path: Path = PUBLISH_LOG_PATH, now_utc: datetime | None = None) -> int:
    if not log_path.exists():
        return 0
    now = now_utc or datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=24)
    count = 0
    try:
        for line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except Exception:
                continue
            if str(entry.get("telegram_status") or "").lower() != "telegram_sent":
                continue
            ts = entry.get("timestamp")
            if not ts:
                continue
            try:
                dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
                if not dt.tzinfo:
                    dt = dt.replace(tzinfo=timezone.utc)
                if dt >= cutoff:
                    count += 1
            except Exception:
                continue
    except Exception:
        return 0
    return count


def _build_teaser_text(
    *,
    media_kind: str,
    headline: str,
    context: str = "",
    include_app_tip: bool = False,
) -> str:
    hl = re.sub(r"\s+", " ", (headline or "New Cricket Update")).strip()
    ctx = re.sub(r"\s+", " ", (context or "")).strip()
    dup_ctx = _is_duplicate_summary(hl, ctx)

    if media_kind == "reel":
        base = hl if dup_ctx else f"{hl}\n\n{ctx}"
        text = _truncate(base, MAX_REEL_HOOK_CHARS, preserve_newlines=True)
        if include_app_tip:
            text = _truncate(
                f"{text}\n\nOpen in the Instagram app to watch & share.",
                MAX_PHOTO_CAPTION_CHARS,
                preserve_newlines=True,
            )
        return text

    # Static post: headline and summary separated by a blank line; skip duplicate summary
    line1 = _truncate(hl, 200)
    if dup_ctx:
        body = line1
    else:
        line2 = _truncate(ctx, 360)
        body = f"{line1}\n\n{line2}"
    if include_app_tip:
        body += "\n\nTap below (open in the IG app to comment & follow)."
    return _truncate(body, MAX_PHOTO_CAPTION_CHARS, preserve_newlines=True)


def _build_reply_markup(media_kind: str, permalink: str, *, include_follow_row: bool = False) -> dict[str, Any]:
    url = permalink if permalink.startswith(("http://", "https://")) else DEFAULT_PROFILE_URL
    if media_kind == "reel":
        primary_btn = {"text": "Watch Full Reel on Instagram", "url": url, "style": "danger"}
    else:
        primary_btn = {"text": "Full Breakdown on Instagram", "url": url, "style": "primary"}

    rows: list[list[dict[str, str]]] = [[primary_btn]]
    if include_follow_row:
        rows.append([{"text": "Open @cricketcodes on Instagram", "url": DEFAULT_PROFILE_URL}])
    return {"inline_keyboard": rows}


def send_telegram_teaser(
    *,
    media_kind: str,
    permalink: str,
    headline: str,
    context: str = "",
    image_path: Path | str | None = None,
    importance_score: int | None = None,
    log_path: Path = PUBLISH_LOG_PATH,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Send a Telegram channel teaser driving subscribers to Instagram.

    Always returns gracefully without raising on missing config, daily cap,
    or transient Telegram errors.
    """
    enabled = _env_bool("TELEGRAM_CROSSPOST_ENABLED", True)
    if not enabled:
        print("[telegram] Cross-posting disabled (TELEGRAM_CROSSPOST_ENABLED=false); skipping.")
        return {"status": "telegram_skipped", "reason": "disabled"}

    token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
    chat_id = (os.getenv("TELEGRAM_CHAT_ID") or "").strip()
    if not token or not chat_id:
        print("[telegram] TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID not set; skipping cleanly.")
        return {"status": "telegram_skipped", "reason": "missing_env"}

    kind = "reel" if str(media_kind).lower() == "reel" else "post"
    max_daily = max(0, _env_int("TELEGRAM_MAX_DAILY_ALERTS", 0))
    sent_24h = _count_daily_telegram_alerts(log_path) if max_daily > 0 else 0
    if max_daily > 0 and sent_24h >= max_daily:
        print(f"[telegram] Daily Telegram cap reached ({sent_24h}/{max_daily}); skipping alert.")
        return {"status": "telegram_skipped", "reason": f"daily_cap_reached({sent_24h}/{max_daily})"}

    safe_permalink = (permalink or "").strip() or DEFAULT_PROFILE_URL
    include_tip = (importance_score is not None and importance_score >= 9)
    teaser_text = _build_teaser_text(
        media_kind=kind,
        headline=headline,
        context=context,
        include_app_tip=include_tip,
    )
    reply_markup = _build_reply_markup(kind, safe_permalink, include_follow_row=include_tip)

    # Reels ALWAYS prefer sendPhoto thumbnail (NEVER sendVideo!).
    # Static posts default to sendPhoto (TELEGRAM_SEND_POST_IMAGE=true), falling back to sendMessage if missing/upload fails.
    send_post_img = _env_bool("TELEGRAM_SEND_POST_IMAGE", True)
    img_file = Path(image_path) if image_path else None
    use_photo = (
        (kind == "reel" or send_post_img)
        and img_file is not None
        and img_file.exists()
        and img_file.suffix.lower() in {".jpg", ".jpeg", ".png"}
        and img_file.stat().st_size <= MAX_PHOTO_BYTES
    )

    method = "sendPhoto" if use_photo else "sendMessage"
    url = f"https://api.telegram.org/bot{token}/{method}"

    if dry_run:
        preview_payload = {
            "method": method,
            "chat_id": chat_id,
            "text_or_caption": _truncate(
                teaser_text,
                MAX_PHOTO_CAPTION_CHARS if use_photo else MAX_MESSAGE_CHARS,
                preserve_newlines=True,
            ),
            "reply_markup": reply_markup,
            "image_path": str(img_file) if use_photo else None,
        }
        print(f"[telegram] DRY RUN: {json.dumps(preview_payload, ensure_ascii=False)}")
        return {"status": "telegram_dry_run", "method": method, "payload": preview_payload}

    def _post_message() -> dict[str, Any]:
        msg_url = f"https://api.telegram.org/bot{token}/sendMessage"
        body_text = _truncate(teaser_text, MAX_MESSAGE_CHARS, preserve_newlines=True)
        resp_m = requests.post(
            msg_url,
            json={
                "chat_id": chat_id,
                "text": body_text,
                "disable_web_page_preview": False,
                "reply_markup": reply_markup,
            },
            timeout=20,
        )
        if not resp_m.ok:
            print(
                f"[telegram] WARN: sendMessage returned HTTP {resp_m.status_code}: {_scrub(resp_m.text, token)}",
                file=sys.stderr,
            )
            return {"status": "telegram_skipped", "reason": f"http_{resp_m.status_code}"}
        print(f"[telegram] telegram_sent via sendMessage ({kind}) -> {safe_permalink}")
        return {"status": "telegram_sent", "method": "sendMessage", "permalink": safe_permalink}

    try:
        if use_photo and img_file is not None:
            caption = _truncate(teaser_text, MAX_PHOTO_CAPTION_CHARS, preserve_newlines=True)
            with img_file.open("rb") as fh:
                resp = requests.post(
                    url,
                    data={
                        "chat_id": chat_id,
                        "caption": caption,
                        "reply_markup": json.dumps(reply_markup, ensure_ascii=False),
                    },
                    files={"photo": (img_file.name, fh)},
                    timeout=20,
                )
            if not resp.ok:
                print(
                    f"[telegram] WARN: sendPhoto returned HTTP {resp.status_code}: {_scrub(resp.text, token)}; falling back to sendMessage.",
                    file=sys.stderr,
                )
                return _post_message()
            print(f"[telegram] telegram_sent via sendPhoto ({kind}) -> {safe_permalink}")
            return {"status": "telegram_sent", "method": "sendPhoto", "permalink": safe_permalink}

        return _post_message()
    except Exception as exc:
        if use_photo:
            print(
                f"[telegram] WARN: sendPhoto error ({type(exc).__name__}: {_scrub(exc, token)}); falling back to sendMessage.",
                file=sys.stderr,
            )
            try:
                return _post_message()
            except Exception as exc2:
                print(
                    f"[telegram] WARN: sendMessage fallback error ({type(exc2).__name__}: {_scrub(exc2, token)})",
                    file=sys.stderr,
                )
                return {"status": "telegram_skipped", "reason": "request_error"}
        print(f"[telegram] WARN: {method} error ({type(exc).__name__}: {_scrub(exc, token)})", file=sys.stderr)
        return {"status": "telegram_skipped", "reason": "request_error"}


def main() -> int:
    parser = argparse.ArgumentParser(description="Send a @cricketcodes Instagram teaser alert to Telegram.")
    parser.add_argument("--kind", choices=["post", "reel"], required=True)
    parser.add_argument("--permalink", default=DEFAULT_PROFILE_URL)
    parser.add_argument("--headline", required=True)
    parser.add_argument("--context", default="")
    parser.add_argument("--image", default=None, help="Thumbnail/cover path for Reels (or opted-in posts).")
    parser.add_argument("--importance-score", type=int, default=None)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    send_telegram_teaser(
        media_kind=args.kind,
        permalink=args.permalink,
        headline=args.headline,
        context=args.context,
        image_path=args.image,
        importance_score=args.importance_score,
        dry_run=args.dry_run,
    )
    # Always exit 0 so Telegram never fails or blocks the main pipeline job
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
