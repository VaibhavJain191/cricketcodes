"""Free breaking cricket news watcher polling ESPNcricinfo RSS.

Polls https://www.espncricinfo.com/rss/content/story/feeds/0.xml with a non-browser
User-Agent (CricketCodesBot/1.0), checks shared output/.pipeline.lock, deduplicates
against output/used_urls.json and 48h rolling output/used_stories.json (Gemini
semantic check), skips promos, and routes unique news to make_post.py + publish_ig.py.

Usage:
  python -u pipeline/watch_web_news.py --once --dry-run
  python -u pipeline/watch_web_news.py --once --max-age-hours 2 --publish
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

import requests
from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parent.parent
OUTPUT_DIR = ROOT_DIR / "output"
POSTS_DIR = OUTPUT_DIR / "posts"
ESPN_RSS_URLS = [
    "https://www.cricinfo.com/rss/content/story/feeds/0.xml",
    "https://www.espncricinfo.com/rss/content/story/feeds/0.xml",
]
NON_BROWSER_HEADERS = {
    "User-Agent": "CricketCodesBot/1.0 (+https://instagram.com/cricketcodes)",
    "Accept": "application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
}

load_dotenv(ROOT_DIR / ".env")

try:
    from pipeline.dedup import (
        append_publish_log,
        check_duplicate_and_promo,
        compute_image_dhash,
        is_duplicate_story,
        is_throwback_or_old_news,
        is_within_max_age,
        load_used_urls,
        pipeline_lock,
        save_used_story,
        save_used_url,
    )
    from pipeline.publish_ig import get_quota_status
    from pipeline.security import redact_secrets
    from pipeline.make_post import check_subject_story_cooldown, format_source_credit, record_used_photo
    from pipeline.importance_gate import check_daily_publish_caps, score_post_importance
    from pipeline.notify_telegram import DEFAULT_PROFILE_URL, send_telegram_teaser
except ImportError:
    from dedup import (
        append_publish_log,
        check_duplicate_and_promo,
        compute_image_dhash,
        is_duplicate_story,
        is_throwback_or_old_news,
        is_within_max_age,
        load_used_urls,
        pipeline_lock,
        save_used_story,
        save_used_url,
    )
    from publish_ig import get_quota_status
    from security import redact_secrets
    from make_post import check_subject_story_cooldown, format_source_credit, record_used_photo
    from importance_gate import check_daily_publish_caps, score_post_importance
    from notify_telegram import DEFAULT_PROFILE_URL, send_telegram_teaser

TAG_RE = re.compile(r"<[^>]+>")
PHOTO_SOURCE_RE = re.compile(r"PHOTO_SOURCE=([a-z0-9_-]+)")
SKIP_REASON_RE = re.compile(r"SKIP_REASON=([a-z0-9_-]+)")
POST_META_RE = re.compile(r"POST_META_JSON=(\{.*\})")
MEDIA_ID_RE = re.compile(r"PUBLISHED media_id=([A-Za-z0-9_-]+)")
PERMALINK_RE = re.compile(r"PERMALINK=(https?://\S+)")
IST_TZ = timezone(timedelta(hours=5, minutes=30))


def _strip_html(text: str | None) -> str:
    if not text:
        return ""
    return re.sub(r"\s+", " ", TAG_RE.sub(" ", html.unescape(text))).strip()


def _parse_pub_date(raw: str) -> datetime | None:
    if not raw:
        return None
    try:
        dt = parsedate_to_datetime(raw.strip())
        return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def fetch_espn_rss(timeout: int = 15) -> list[dict[str, Any]]:
    last_exc: Exception | None = None
    resp = None
    for rss_url in ESPN_RSS_URLS:
        try:
            r = requests.get(rss_url, headers=NON_BROWSER_HEADERS, timeout=timeout)
            r.raise_for_status()
            resp = r
            print(f"[watch_web_news] RSS fetched from: {rss_url}")
            break
        except Exception as exc:
            last_exc = exc
            print(f"[watch_web_news] WARN: RSS failed for {rss_url} ({redact_secrets(exc, max_len=180)})", file=sys.stderr)
    if resp is None:
        assert last_exc is not None
        raise last_exc
    root = ET.fromstring(resp.content)
    items: list[dict[str, Any]] = []
    for el in root.findall(".//item"):
        title = _strip_html(el.findtext("title"))
        link = (el.findtext("link") or "").strip()
        desc = _strip_html(el.findtext("description"))
        pub_raw = (el.findtext("pubDate") or "").strip()
        if not title or not link.startswith("http"):
            continue
        dt = _parse_pub_date(pub_raw)
        if dt is None:
            print(f"[watch_web_news] SKIP_OLD_OR_NO_TIMESTAMP: {title} (raw_pubDate={pub_raw!r})")
            continue
        items.append(
            {
                "title": title,
                "url": link,
                "summary": desc[:400],
                "published_at": dt,
                "published_iso": dt.astimezone(timezone.utc).isoformat(),
                "slug": hashlib.sha1(link.encode("utf-8")).hexdigest()[:10],
            }
        )
    # Oldest -> newest for chronological publishing
    items.sort(key=lambda x: x["published_at"])
    return items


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


def run_cycle(*, max_age_hours: int, publish: bool, dry_run: bool, max_items: int | None) -> int:
    with pipeline_lock("watch_web_news") as acquired:
        if not acquired:
            return 0

        items = fetch_espn_rss()
        used_urls = load_used_urls()
        now_utc = datetime.now(timezone.utc)
        fresh = []
        for it in items:
            if it["url"] in used_urls:
                continue
            ok_age, age_reason = is_within_max_age(it.get("published_at"), max_age_hours, now_utc=now_utc)
            if not ok_age:
                print(f"[watch_web_news] {age_reason}: {it['title']}")
                continue
            fresh.append(it)
        print(
            f"[watch_web_news] Fetched {len(items)} RSS items | "
            f"{len(fresh)} fresh unused in last {max_age_hours}h (used_urls={len(used_urls)})"
        )
        if max_items is not None:
            fresh = fresh[-max_items:]

        if dry_run:
            for it in fresh[:5]:
                ist = it["published_at"].astimezone(IST_TZ).strftime("%Y-%m-%d %H:%M:%S IST")
                print(f"  [dry-run] {ist} | {it['title']} | {it['url']}")
            return len(fresh)

        processed = 0
        for it in fresh:
            story_text = f"Headline: {it['title']}\nSummary: {it['summary']}"
            tb_hit, tb_reason = is_throwback_or_old_news(it["summary"], it["title"])
            if tb_hit:
                print(f"[watch_web_news] SKIP_OLD_THROWBACK: {it['title']} ({tb_reason})")
                save_used_url(it["url"], {"title": it["title"], "status": "skipped_old_throwback", "reason": tb_reason})
                continue

            dup_pre = is_duplicate_story(it["summary"], headline=it["title"])
            if dup_pre["is_duplicate"]:
                print(f"[watch_web_news] {dup_pre['reason']} — {it['title']}")
                save_used_url(it["url"], {"title": it["title"], "status": "skipped_duplicate_story", "reason": dup_pre["reason"]})
                append_publish_log({"shortcode": f"rss_{it['slug']}", "type": "rss_post", "media_kind": "post", "importance_score": None, "media_id": None, "status": "skipped_duplicate_story", "url": it["url"], "headline": it["title"]})
                continue

            cooldown = check_subject_story_cooldown(headline=it["title"], text=it["summary"])
            if cooldown["skip"]:
                print(f"[watch_web_news] SKIP COOLDOWN: {it['title']} ({cooldown['reason']})")
                save_used_url(it["url"], {"title": it["title"], "status": "skipped_cooldown", "reason": cooldown["reason"]})
                continue

            check = check_duplicate_and_promo(caption=story_text)
            if check["skip_promo"]:
                print(f"[watch_web_news] SKIP PROMO: {it['title']} ({check['reason']})")
                save_used_url(it["url"], {"title": it["title"], "status": "skipped_promo"})
                continue
            if check["is_duplicate"]:
                print(f"[watch_web_news] SKIP DUPLICATE of {check['duplicate_of']}: {it['title']}")
                save_used_url(it["url"], {"title": it["title"], "status": "skipped_duplicate"})
                continue

            outlet_name = format_source_credit("web", it["url"])
            imp = score_post_importance(
                headline=it["title"],
                summary=it["summary"],
                source=outlet_name,
                text=story_text,
            )
            imp_score = int(imp["score"])
            if not imp["pass"]:
                print(f"[watch_web_news] SKIP LOW IMPORTANCE (score={imp_score}): {it['title']} ({imp['reason']})")
                save_used_url(it["url"], {"title": it["title"], "status": "skipped_low_importance", "importance_score": imp_score, "reason": imp["reason"]})
                append_publish_log({"shortcode": f"rss_{it['slug']}", "type": "rss_post", "media_kind": "post", "importance_score": imp_score, "media_id": None, "status": "skipped_low_importance", "url": it["url"]})
                continue

            if publish:
                cap = check_daily_publish_caps("post", importance_score=imp_score)
                if not cap["allowed"]:
                    if cap["action"] == "defer":
                        print(f"[watch_web_news] DEFER (spacing): {it['title']} — {cap['reason']} (leaving unseen for later tick)")
                        continue
                    print(f"[watch_web_news] CAP REACHED: {cap['reason']} — stopping post loop cleanly.")
                    break
                try:
                    usage, total = get_quota_status()
                    print(f"[watch_web_news] Dynamic IG quota: {usage}/{total} | caps={cap['counts']}")
                    if usage >= total:
                        print("[watch_web_news] Quota exhausted; stopping publish loop cleanly.")
                        break
                except Exception as exc:
                    print(f"[watch_web_news] WARN: Quota check failed ({redact_secrets(exc, max_len=180)})", file=sys.stderr)

            POSTS_DIR.mkdir(parents=True, exist_ok=True)
            out_png = POSTS_DIR / f"rss_{it['slug']}.png"
            out_txt = POSTS_DIR / f"rss_{it['slug']}.txt"
            cmd = [
                sys.executable,
                "-u",
                "pipeline/make_post.py",
                "--text", story_text,
                "--source", outlet_name,
                "--source-type", "web",
                "--article-url", it["url"],
                "--output", str(out_png),
                "--caption-out", str(out_txt),
            ]
            print(f"[watch_web_news] Rendering RSS post: {it['title']} -> {out_png.name}")
            rc, output = _run_streaming(cmd)
            if rc != 0:
                print(f"[watch_web_news] ERROR: make_post.py exited {rc}", file=sys.stderr)
                continue

            m_src = PHOTO_SOURCE_RE.search(output)
            photo_source = m_src.group(1) if m_src else "unknown"
            m_skip = SKIP_REASON_RE.search(output)
            skip_reason = m_skip.group(1) if m_skip else ""
            m_meta = POST_META_RE.search(output)
            meta = json.loads(m_meta.group(1)) if m_meta else {}

            if skip_reason == "insufficient_source_facts":
                pub_status = "skipped_insufficient_source_facts"
                print(f"[watch_web_news] SKIP_INSUFFICIENT_SOURCE_FACTS: {it['title']} -> marking seen.")
                save_used_url(it["url"], {"title": it["title"], "status": pub_status, "ig_media_id": None})
                append_publish_log({"shortcode": f"rss_{it['slug']}", "type": "rss_post", "media_kind": "post", "importance_score": imp_score, "media_id": None, "status": pub_status, "url": it["url"]})
                continue

            if skip_reason == "no_fresh_photo" or photo_source == "none":
                pub_status = "skipped_no_fresh_photo"
                print(f"[watch_web_news] SKIP (no fresh photo): {it['title']} -> marking seen.")
                save_used_url(it["url"], {"title": it["title"], "status": pub_status, "ig_media_id": None})
                append_publish_log({"shortcode": f"rss_{it['slug']}", "type": "rss_post", "media_kind": "post", "importance_score": imp_score, "media_id": None, "status": pub_status, "url": it["url"]})
                continue

            # Post-LLM 72h cross-source dedup + cooldown check
            dup_post = is_duplicate_story(
                story_text,
                subject_name=str(meta.get("subject_name") or ""),
                headline=str(meta.get("headline") or it["title"]),
                media_kind="rss_post",
                image_paths=[out_png] if out_png.exists() else None,
            )
            post_cd = check_subject_story_cooldown(
                subject_name=str(meta.get("subject_name") or ""),
                headline=str(meta.get("headline") or it["title"]),
                text=story_text,
            )
            pub_status = "rendered_only"
            media_id = None
            if dup_post["is_duplicate"]:
                pub_status = "skipped_duplicate_story"
                print(f"[watch_web_news] {dup_post['reason']} (post-LLM) — {it['title']}")
                append_publish_log({"shortcode": f"rss_{it['slug']}", "type": "rss_post", "media_kind": "post", "importance_score": imp_score, "media_id": None, "status": pub_status, "url": it["url"], "subject_name": str(meta.get("subject_name") or ""), "headline": str(meta.get("headline") or it["title"])})
            elif post_cd["skip"]:
                pub_status = "skipped_cooldown"
                print(f"[watch_web_news] SKIP COOLDOWN (post-LLM): {it['title']} ({post_cd['reason']})")
                append_publish_log({"shortcode": f"rss_{it['slug']}", "type": "rss_post", "media_kind": "post", "importance_score": imp_score, "media_id": None, "status": pub_status, "url": it["url"]})
            elif publish:
                if photo_source == "gradient":
                    pub_status = "skipped_gradient_fallback"
                    print(f"[watch_web_news] QUALITY GATE: Skipping publish for {it['slug']} (blank gradient fallback).")
                    append_publish_log({"shortcode": f"rss_{it['slug']}", "type": "rss_post", "media_kind": "post", "importance_score": imp_score, "media_id": None, "status": pub_status, "url": it["url"]})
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
                    permalink = DEFAULT_PROFILE_URL
                    tg_status = "telegram_skipped"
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
                            headline=str(meta.get("headline") or it["title"]),
                            context=it["summary"][:220],
                            image_path=out_png,
                            importance_score=imp_score,
                        )
                        tg_status = str(tg_res.get("status") or "telegram_skipped")
                    rss_hashes = [h for h in [compute_image_dhash(out_png)] if h] if out_png.exists() else []
                    append_publish_log({
                        "shortcode": f"rss_{it['slug']}", "type": "rss_post", "media_kind": "rss_post",
                        "importance_score": imp_score, "media_id": media_id, "permalink": permalink if media_id else None,
                        "telegram_status": tg_status, "status": pub_status, "url": it["url"],
                        "source_handle": outlet_name,
                        "published_at": datetime.now(timezone.utc).isoformat(),
                        "subject_name": str(meta.get("subject_name") or ""),
                        "headline": str(meta.get("headline") or it["title"]),
                        "caption_excerpt": str(it["summary"] or "")[:240],
                        "visual_hashes": rss_hashes,
                    })

            save_used_url(it["url"], {"title": it["title"], "status": pub_status, "ig_media_id": media_id})
            if media_id:
                record_used_photo(str(meta.get("source_url") or ""))
                save_used_story(
                    headline=str(meta.get("headline") or it["title"]),
                    subject=str(meta.get("subject_name") or ""),
                    summary=it["summary"],
                    source=outlet_name,
                    source_handle=outlet_name,
                    media_kind="rss_post",
                    visual_hashes=rss_hashes if publish else [],
                    ref_id=f"rss_{it['slug']}",
                )
            processed += 1
            if publish and processed < len(fresh) and pub_status == "published":
                print("[watch_web_news] Pausing 30s between back-to-back publishes...", flush=True)
                time.sleep(30)

        print(f"[watch_web_news] Done. Processed {processed} unique RSS item(s).")
        return processed


def main() -> int:
    parser = argparse.ArgumentParser(description="Poll ESPNcricinfo RSS for breaking cricket news.")
    parser.add_argument("--once", action="store_true", help="Run a single poll and exit.")
    parser.add_argument("--max-age-hours", type=int, default=4, help="Only consider items newer than N hours.")
    parser.add_argument("--max-items", type=int, default=None, help="Optional cap on items processed.")
    parser.add_argument("--publish", action="store_true", help="Auto-publish via pipeline/publish_ig.py.")
    parser.add_argument("--dry-run", action="store_true", help="Fetch and print candidates without rendering/publishing.")
    args = parser.parse_args()

    run_cycle(
        max_age_hours=args.max_age_hours,
        publish=args.publish,
        dry_run=args.dry_run,
        max_items=args.max_items,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
