"""Automated Instagram page watcher & split-lane multi-provider publisher for @cricketcodes.

Groups (config/video_sources.json -> instagram_groups):
  - priority : cricbuzzofficial, espncricinfo
               Publish ALL unseen non-promo unique posts (sorted oldest -> newest),
               enforcing PHOTO_SOURCE=gradient gate, dynamic content_publishing_limit check,
               and 30s pause between back-to-back publishes.
  - official : icc, indiancricketteam, skysportscricket, cricketcomau
               Same used_stories.json 48h semantic dedup + gradient gate.
  - reels    : starsportsindia, sonysportsnetwork, sonylivindia
               Breaking-News Reservation Gate (skip Reels if quota_usage >= 80),
               saves candidates to output/reel_candidates.json, runs cricket-only filter
               (fast keyword reject + Gemini Vision thumbnail check), enforces
               --reel-min-age-mins 15 and --reel-window-mins 90, ranks by velocity
               (playCount / max(age_mins, 10); fallback likeCount*10 + commentCount*25 only
               when playCount is None), publishes only #1 per hour, and falls back to
               official YouTube Shorts RSS (make_reel_overlay.py) if all IG Reel providers fail.

Shared lockfile: output/.pipeline.lock (15-min stale-lock cleanup).
"""

from __future__ import annotations

import argparse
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
CONFIG_PATH = ROOT_DIR / "config" / "video_sources.json"
OUTPUT_DIR = ROOT_DIR / "output"
POSTS_DIR = OUTPUT_DIR / "posts"
REELS_DIR = OUTPUT_DIR / "reels"
REEL_CANDIDATES_PATH = OUTPUT_DIR / "reel_candidates.json"
TEMP_DIR = OUTPUT_DIR / "_ig_watch_tmp"

load_dotenv(ROOT_DIR / ".env")

try:
    from pipeline.dedup import (
        append_publish_log,
        check_duplicate_and_promo,
        compute_image_dhash,
        evaluate_reel_with_vision,
        extract_video_frame_dhashes,
        is_cricket_reel,
        is_duplicate_story,
        is_throwback_or_old_news,
        is_within_max_age,
        load_used_ig_posts,
        pipeline_lock,
        save_used_ig_post,
        save_used_story,
    )
    from pipeline.ig_providers import (
        enrich_igramapi_media,
        enrich_scrapeeverything_post,
        fetch_apify_laptime,
        fetch_with_failover,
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
        evaluate_reel_with_vision,
        extract_video_frame_dhashes,
        is_cricket_reel,
        is_duplicate_story,
        is_throwback_or_old_news,
        is_within_max_age,
        load_used_ig_posts,
        pipeline_lock,
        save_used_ig_post,
        save_used_story,
    )
    from ig_providers import (
        enrich_igramapi_media,
        enrich_scrapeeverything_post,
        fetch_apify_laptime,
        fetch_with_failover,
    )
    from publish_ig import get_quota_status
    from security import redact_secrets
    from make_post import check_subject_story_cooldown, format_source_credit, record_used_photo
    from importance_gate import check_daily_publish_caps, score_post_importance
    from notify_telegram import DEFAULT_PROFILE_URL, send_telegram_teaser

IST_TZ = timezone(timedelta(hours=5, minutes=30))
MEDIA_ID_RE = re.compile(r"PUBLISHED media_id=([A-Za-z0-9_-]+)")
PERMALINK_RE = re.compile(r"PERMALINK=(https?://\S+)")
PHOTO_SOURCE_RE = re.compile(r"PHOTO_SOURCE=([a-z0-9_-]+)")
SKIP_REASON_RE = re.compile(r"SKIP_REASON=([a-z0-9_-]+)")
POST_META_RE = re.compile(r"POST_META_JSON=(\{.*\})")

BREAKING_NEWS_RESERVE_THRESHOLD = 80  # Reserve final 20 slots (80..100) for news posts


def load_group_handles(group: str) -> list[str]:
    data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    groups = data.get("instagram_groups") or {}
    if group in groups:
        return [str(h).lstrip("@").strip() for h in groups[group] if str(h).strip()]
    if group == "all":
        return [str(h).lstrip("@").strip() for h in (data.get("instagram_pages") or [])]
    raise ValueError(f"Unknown group '{group}'. Expected: priority, official, reels, all")


def parse_timestamp(raw: Any) -> datetime | None:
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


def format_ist(dt: datetime | None) -> str:
    return dt.astimezone(IST_TZ).strftime("%Y-%m-%d %H:%M:%S IST") if dt else "unknown"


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
    lines: list[str] = []
    assert proc.stdout is not None
    for line in proc.stdout:
        print(line, end="", flush=True)
        lines.append(line)
    return proc.wait(), "".join(lines)


def download_reel_mp4(video_url: str, dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    local_candidate = Path(video_url)
    if local_candidate.exists():
        return local_candidate
    resp = requests.get(video_url, stream=True, timeout=60, headers={"User-Agent": "Mozilla/5.0"})
    resp.raise_for_status()
    with dest.open("wb") as fh:
        for chunk in resp.iter_content(chunk_size=1024 * 64):
            if chunk:
                fh.write(chunk)
    return dest


def invoke_publish_ig(
    media_path: Path,
    caption_path: Path,
    *,
    meta_path: Path | None = None,
    dry_run: bool = False,
) -> tuple[str, str | None]:
    cmd = [
        sys.executable, "-u", "pipeline/publish_ig.py",
        "--media", str(media_path),
        "--caption-file", str(caption_path),
    ]
    if meta_path and meta_path.exists():
        cmd.extend(["--meta-json", str(meta_path)])
    if dry_run:
        cmd.append("--dry-run")
    rc, output = _run_streaming(cmd)
    if rc != 0:
        raise RuntimeError(f"publish_ig.py failed (exit {rc})")
    if dry_run:
        return "dry_run", None
    m = MEDIA_ID_RE.search(output)
    m_pl = PERMALINK_RE.search(output)
    permalink = m_pl.group(1) if m_pl else DEFAULT_PROFILE_URL
    return f"published|{permalink}", (m.group(1) if m else None)


def compute_velocity(item: dict[str, Any], age_mins: float) -> float:
    play = item.get("playCount")
    if play is not None:
        return round(float(play) / max(age_mins, 10.0), 2)
    likes = item.get("likeCount") or 0
    comments = item.get("commentCount") or 0
    return round(float(likes * 10 + comments * 25), 2)


def _apply_duration_quality(velocity: float, duration_s: float | None) -> tuple[bool, float, str]:
    """Reel duration quality filter: skip < 5s, penalize > 90s by x0.5 (prefer Reels tab eligible)."""
    if duration_s is None:
        return True, velocity, "duration_unknown"
    if duration_s < 5.0:
        return False, 0.0, f"too_short({duration_s:.1f}s<5s)"
    if duration_s > 90.0:
        return True, round(velocity * 0.5, 2), f"long_penalty_0.5x({duration_s:.1f}s>90s)"
    return True, velocity, f"ideal_duration({duration_s:.1f}s)"


# ---------------------------------------------------------------------------
# Posts Lane (priority / official)
# ---------------------------------------------------------------------------

def run_posts_group(
    *,
    group: str,
    handles: list[str],
    max_age_hours: int,
    max_posts: int | None,
    provider: str | None,
    publish: bool,
    dry_run: bool,
    only_new: bool | None = None,
) -> int:
    used_store = load_used_ig_posts()
    used_set = set(used_store["used_shortcodes"])
    exclude_urls = [
        str(h.get("url")) for h in used_store.get("history", [])[-30:] if h.get("url")
    ]

    if provider == "apify_laptime":
        items, billing = fetch_apify_laptime(
            handles, lane="posts", group=group, only_new=only_new, return_billing=True
        )
        winner = "apify_laptime"
        print(
            f"[watch_ig] BILLING apify_laptime: run_id={billing['run_id']} "
            f"status={billing['status']} items={billing['item_count']} "
            f"usageTotalUsd=${billing['usage_total_usd']:.6f} "
            f"estimatedEventUsd=${billing.get('estimated_event_usd', 0.0):.6f}"
        )
    else:
        items, winner = fetch_with_failover(
            handles,
            lane="posts",
            group=group,
            forced_provider=provider,
            only_new=only_new,
            exclude_urls=exclude_urls,
        )

    # Enrich scrapeeverything candidates before dedup/filtering (truncated captions at 300 chars)
    if winner == "scrapeeverything":
        enriched: list[dict[str, Any]] = []
        for it in items:
            if it.get("shortcode") and it["shortcode"] not in used_set and len(it.get("caption", "")) >= 280:
                full = enrich_scrapeeverything_post(it.get("url") or it["shortcode"])
                enriched.append(full if full else it)
            else:
                enriched.append(it)
        items = enriched

    now_utc = datetime.now(timezone.utc)
    eligible: list[dict[str, Any]] = []
    for it in items:
        sc = str(it.get("shortcode") or "").strip()
        if not sc or it.get("isPinned"):
            continue
        if sc in used_set and not dry_run:
            continue
        ok_age, age_reason = is_within_max_age(it.get("timestamp"), max_age_hours, now_utc=now_utc)
        if not ok_age:
            print(f"[watch_ig] {age_reason}: {sc} (@{it.get('ownerUsername')})")
            continue
        dt = parse_timestamp(it.get("timestamp"))
        if dt is None:
            continue
        if it.get("type") == "Video":
            continue
        it["_dt"] = dt
        eligible.append(it)

    # Oldest -> newest chronological publishing
    eligible.sort(key=lambda x: x["_dt"])
    if max_posts is not None:
        eligible = eligible[:max_posts]

    print(
        f"[watch_ig] Group '{group}' via '{winner}': "
        f"{len(items)} raw -> {len(eligible)} eligible unseen posts (last {max_age_hours}h)"
    )

    if dry_run:
        for it in eligible:
            print(
                f"  [dry-run] POST {it['shortcode']} | @{it['ownerUsername']} | "
                f"{format_ist(it['_dt'])} | paid={it['isPaidPartnership']} | "
                f"sponsored={it['sponsored']} | likes={it['likeCount']} | "
                f"caption={it['caption'][:90].replace(chr(10), ' ')}"
            )
        return len(eligible)

    processed = 0
    for idx, it in enumerate(eligible):
        sc = it["shortcode"]
        owner = it["ownerUsername"] or "instagram"
        credit = format_source_credit("ig", owner)
        ig_url = it["url"] or f"https://www.instagram.com/p/{sc}/"
        pub_ist = format_ist(it["_dt"])

        if it.get("isPaidPartnership") or it.get("sponsored"):
            print(f"[watch_ig] SKIP PROMO (API flag): {sc} ({credit})")
            save_used_ig_post(sc, {"type": "post", "owner": credit, "publish_status": "skipped_promo", "url": ig_url})
            continue

        tb_hit, tb_reason = is_throwback_or_old_news(it.get("caption", ""))
        if tb_hit:
            print(f"[watch_ig] SKIP_OLD_THROWBACK: {sc} ({credit}) — {tb_reason}")
            save_used_ig_post(sc, {"type": "post", "owner": credit, "publish_status": "skipped_old_throwback", "url": ig_url, "reason": tb_reason})
            continue

        dup_pre = is_duplicate_story(it["caption"])
        if dup_pre["is_duplicate"]:
            print(f"[watch_ig] {dup_pre['reason']} (pre-check): {sc} ({credit})")
            save_used_ig_post(sc, {"type": "post", "owner": credit, "publish_status": "skipped_duplicate_story", "url": ig_url, "reason": dup_pre["reason"]})
            append_publish_log({"shortcode": sc, "type": "post", "media_kind": "post", "importance_score": None, "group": group, "provider": winner, "media_id": None, "status": "skipped_duplicate_story", "owner": credit, "url": ig_url})
            continue

        # Early cooldown check BEFORE make_post.py
        early_cd = check_subject_story_cooldown(headline="", text=it["caption"])
        if early_cd["skip"]:
            print(f"[watch_ig] SKIP COOLDOWN (pre-check): {sc} — {early_cd['reason']}")
            save_used_ig_post(sc, {"type": "post", "owner": credit, "publish_status": "skipped_cooldown", "url": ig_url, "reason": early_cd["reason"]})
            continue

        # Early promo / duplicate check BEFORE make_post.py so promos don't waste Gemini Vision or image lookups
        early_check = check_duplicate_and_promo(
            caption=it["caption"],
            is_paid_partnership=bool(it.get("isPaidPartnership")),
            sponsored_label=bool(it.get("sponsored")),
        )
        if early_check["skip_promo"]:
            print(f"[watch_ig] SKIP PROMO (pre-check): {sc} — {early_check['reason']}")
            save_used_ig_post(sc, {"type": "post", "owner": credit, "publish_status": "skipped_promo", "url": ig_url})
            continue
        if early_check["is_duplicate"]:
            print(f"[watch_ig] SKIP DUPLICATE (pre-check) of {early_check['duplicate_of']}: {sc} — {early_check['reason']}")
            save_used_ig_post(sc, {"type": "post", "owner": credit, "publish_status": "skipped_duplicate", "url": ig_url})
            continue

        # Importance gate (0-10) BEFORE rendering
        imp = score_post_importance(
            headline=it["caption"][:140].replace("\n", " "),
            summary=it["caption"][:400],
            source=credit,
            text=it["caption"],
        )
        imp_score = int(imp["score"])
        if not imp["pass"]:
            print(f"[watch_ig] SKIP LOW IMPORTANCE (score={imp_score}): {sc} — {imp['reason']}")
            save_used_ig_post(sc, {"type": "post", "owner": credit, "publish_status": "skipped_low_importance", "importance_score": imp_score, "url": ig_url, "reason": imp["reason"]})
            append_publish_log({"shortcode": sc, "type": "post", "media_kind": "post", "importance_score": imp_score, "group": group, "provider": winner, "media_id": None, "status": "skipped_low_importance", "owner": credit, "url": ig_url})
            continue

        if publish:
            cap = check_daily_publish_caps("post", importance_score=imp_score)
            if not cap["allowed"]:
                if cap["action"] == "defer":
                    print(f"[watch_ig] DEFER (spacing): {sc} — {cap['reason']} (leaving unseen for later tick)")
                    continue
                print(f"[watch_ig] CAP REACHED: {cap['reason']} — stopping cleanly.")
                break
            try:
                usage, total = get_quota_status()
                print(f"[watch_ig] Dynamic IG quota: {usage}/{total} | caps={cap['counts']}")
                if usage >= total:
                    print("[watch_ig] Quota exhausted; stopping cleanly.")
                    break
            except Exception as exc:
                print(f"[watch_ig] WARN: Quota check failed ({redact_secrets(exc, max_len=180)})", file=sys.stderr)

        POSTS_DIR.mkdir(parents=True, exist_ok=True)
        out_png = POSTS_DIR / f"{sc}.png"
        out_txt = POSTS_DIR / f"{sc}.txt"
        cmd = [
            sys.executable, "-u", "pipeline/make_post.py",
            "--text", it["caption"] or f"Update from {credit}",
            "--source", credit,
            "--source-type", "ig",
            "--output", str(out_png),
            "--caption-out", str(out_txt),
        ]
        if it.get("displayUrl"):
            cmd.extend(["--source-image", it["displayUrl"]])

        print(f"[watch_ig] Item URL: {ig_url} | Published: {pub_ist} | Author: {credit}")
        rc, output = _run_streaming(cmd)
        if rc != 0:
            print(f"[watch_ig] ERROR: make_post.py exited {rc} for {sc}", file=sys.stderr)
            continue

        m_src = PHOTO_SOURCE_RE.search(output)
        photo_source = m_src.group(1) if m_src else "unknown"
        m_skip = SKIP_REASON_RE.search(output)
        skip_reason = m_skip.group(1) if m_skip else ""
        m_meta = POST_META_RE.search(output)
        meta = json.loads(m_meta.group(1)) if m_meta else {}

        if skip_reason == "insufficient_source_facts":
            pub_status = "skipped_insufficient_source_facts"
            print(f"[watch_ig] SKIP_INSUFFICIENT_SOURCE_FACTS: {sc} ({credit}) -> marking seen.")
            save_used_ig_post(sc, {
                "type": "post", "group": group, "provider": winner, "owner": credit,
                "published_at": it["_dt"].isoformat(), "published_ist": pub_ist, "url": ig_url,
                "photo_source": "none", "publish_status": pub_status, "ig_media_id": None,
            })
            append_publish_log({
                "shortcode": sc, "type": "post", "media_kind": "post", "importance_score": imp_score,
                "group": group, "provider": winner, "media_id": None, "status": pub_status,
                "owner": credit, "url": ig_url,
            })
            continue

        if skip_reason == "no_fresh_photo" or photo_source == "none":
            pub_status = "skipped_no_fresh_photo"
            print(f"[watch_ig] SKIP (no fresh photo): {sc} ({credit}) -> marking seen.")
            save_used_ig_post(sc, {
                "type": "post", "group": group, "provider": winner, "owner": credit,
                "published_at": it["_dt"].isoformat(), "published_ist": pub_ist, "url": ig_url,
                "photo_source": "none", "publish_status": pub_status, "ig_media_id": None,
            })
            append_publish_log({
                "shortcode": sc, "type": "post", "media_kind": "post", "importance_score": imp_score,
                "group": group, "provider": winner, "media_id": None, "status": pub_status,
                "owner": credit, "url": ig_url,
            })
            continue

        # Post-LLM player/story cooldown using Gemini's exact extracted subject_name & headline
        post_cd = check_subject_story_cooldown(
            subject_name=str(meta.get("subject_name") or ""),
            headline=str(meta.get("headline") or it["caption"][:120]),
            text=it["caption"],
        )
        # Semantic 48h dedup + promo check across caption + Vision OCR text
        dedup_res = check_duplicate_and_promo(
            caption=it["caption"],
            extracted_image_text=str(meta.get("extracted_image_text") or ""),
            subject_name=str(meta.get("subject_name") or ""),
            is_paid_partnership=bool(it.get("isPaidPartnership")),
            sponsored_label=bool(it.get("sponsored")),
        )
        pub_status = "rendered_only"
        media_id = None
        ocr_tb_hit, ocr_tb_reason = is_throwback_or_old_news(it.get("caption", ""), str(meta.get("extracted_image_text") or ""))
        dup_post = is_duplicate_story(
            f"{it['caption']} {meta.get('extracted_image_text') or ''}",
            subject_name=str(meta.get("subject_name") or ""),
            headline=str(meta.get("headline") or ""),
            media_kind="post",
            image_paths=[out_png] if out_png.exists() else None,
        )
        if ocr_tb_hit:
            pub_status = "skipped_old_throwback"
            print(f"[watch_ig] SKIP_OLD_THROWBACK (post-OCR): {sc} — {ocr_tb_reason}")
        elif dup_post["is_duplicate"]:
            pub_status = "skipped_duplicate_story"
            print(f"[watch_ig] {dup_post['reason']} (post-copy): {sc} ({credit})")
        elif post_cd["skip"]:
            pub_status = "skipped_cooldown"
            print(f"[watch_ig] SKIP COOLDOWN (post-LLM): {sc} — {post_cd['reason']}")
        elif dedup_res["skip_promo"]:
            pub_status = "skipped_promo"
            print(f"[watch_ig] SKIP PROMO (Gemini): {sc} — {dedup_res['reason']}")
        elif dedup_res["is_duplicate"]:
            pub_status = "skipped_duplicate"
            print(f"[watch_ig] SKIP DUPLICATE of {dedup_res['duplicate_of']}: {sc} — {dedup_res['reason']}")
        elif publish:
            permalink = DEFAULT_PROFILE_URL
            tg_status = "telegram_skipped"
            if photo_source == "gradient":
                pub_status = "skipped_gradient_fallback"
                print(f"[watch_ig] QUALITY GATE: Skipping publish for {sc} (blank gradient fallback).")
            else:
                try:
                    raw_status, media_id = invoke_publish_ig(
                        out_png,
                        out_txt,
                        meta_path=out_png.with_suffix(".meta.json"),
                        dry_run=False,
                    )
                    if "|" in raw_status:
                        pub_status, permalink = raw_status.split("|", 1)
                    else:
                        pub_status, permalink = raw_status, DEFAULT_PROFILE_URL
                except Exception as exc:
                    pub_status = "publish_error"
                    permalink = DEFAULT_PROFILE_URL
                    print(f"[watch_ig] ERROR publishing {sc}: {redact_secrets(exc, max_len=180)}", file=sys.stderr)
                if media_id:
                    tg_res = send_telegram_teaser(
                        media_kind="post",
                        permalink=permalink,
                        headline=str(meta.get("headline") or it["caption"][:120]),
                        context=it["caption"][:220],
                        image_path=out_png,
                        importance_score=imp_score,
                    )
                    tg_status = str(tg_res.get("status") or "telegram_skipped")
            post_hashes = [h for h in [compute_image_dhash(out_png)] if h] if out_png.exists() else []
            append_publish_log({
                "shortcode": sc, "type": "post", "media_kind": "post", "importance_score": imp_score,
                "group": group, "provider": winner, "media_id": media_id,
                "permalink": permalink if media_id else None, "telegram_status": tg_status,
                "status": pub_status, "owner": credit, "source_handle": credit, "url": ig_url,
                "published_at": datetime.now(timezone.utc).isoformat(),
                "subject_name": str(meta.get("subject_name") or ""),
                "headline": str(meta.get("headline") or it["caption"][:120]),
                "caption_excerpt": str(it["caption"] or "")[:240],
                "visual_hashes": post_hashes,
            })

        save_used_ig_post(sc, {
            "type": "post", "group": group, "provider": winner, "owner": credit,
            "published_at": it["_dt"].isoformat(), "published_ist": pub_ist, "url": ig_url,
            "photo_source": photo_source, "publish_status": pub_status, "ig_media_id": media_id,
        })
        if media_id:
            record_used_photo(str(meta.get("source_url") or ""))
            save_used_story(
                headline=str(meta.get("headline") or it["caption"][:80]),
                subject=str(meta.get("subject_name") or ""),
                summary=it["caption"][:240],
                source=credit,
                source_handle=credit,
                media_kind="post",
                visual_hashes=post_hashes if publish else [],
                ref_id=sc,
            )
        processed += 1
        if publish and pub_status == "published" and idx < len(eligible) - 1:
            print("[watch_ig] Pausing 30s between back-to-back publishes...", flush=True)
            time.sleep(30)

    return processed


# ---------------------------------------------------------------------------
# Reels Lane (balanced cricket broadcaster + board/league rotation)
# ---------------------------------------------------------------------------

PRIORITY_REEL_BROADCASTERS = {
    "starsportsindia",
    "foxcricket",
    "skysportscricket",
    "7cricket",
    "cricketcomau",
    "bbl",
    "icc",
}
REEL_BATCH_SIZE = 6

REEL_CATEGORY_MULT = {
    "match_highlight": 1.45,
    "milestone_stat": 1.15,
    "player_moment": 1.10,
    "press_conference": 0.70,
}

MATCH_ACTION_KEYWORDS = (
    "wicket", "six", "four", "yorker", "catch", "bowled", "run out",
    "stumped", "hat-trick", "fifty", "hundred", "century", "finish",
    "thriller", "highlights", "stunner",
)


def _select_reel_batch(handles: list[str], *, batch_size: int = REEL_BATCH_SIZE) -> tuple[list[str], int]:
    """Rotate reels handles in balanced batches: 3 broadcasters + 3 boards/leagues.

    Persists cursor in output/reel_candidates.json (already synced by state_sync.py)
    so Apify usage stays controlled while covering all accounts over successive ticks.
    """
    if len(handles) <= batch_size:
        return list(handles), 0

    broadcasters = [h for h in handles if h.lower() in {"starsportsindia", "foxcricket", "skysportscricket", "7cricket"}]
    others = [h for h in handles if h.lower() not in {"starsportsindia", "foxcricket", "skysportscricket", "7cricket"}]

    prev_idx = 0
    if REEL_CANDIDATES_PATH.exists():
        try:
            prev = json.loads(REEL_CANDIDATES_PATH.read_text(encoding="utf-8"))
            prev_idx = int(prev.get("next_batch_index", 0))
        except Exception:
            prev_idx = 0

    n_b = min(3, len(broadcasters))
    n_o = max(0, batch_size - n_b)
    chosen: list[str] = []
    if broadcasters:
        b_start = (prev_idx * n_b) % len(broadcasters)
        for i in range(n_b):
            chosen.append(broadcasters[(b_start + i) % len(broadcasters)])
    if others:
        o_start = (prev_idx * n_o) % len(others)
        for i in range(n_o):
            h = others[(o_start + i) % len(others)]
            if h not in chosen:
                chosen.append(h)

    return chosen[:batch_size], (prev_idx + 1) % 1000


def compute_reel_rank_score(
    *,
    adj_velocity: float,
    owner: str,
    highlight_score: float,
    is_highlight_or_moment: bool,
    reel_category: str = "",
    caption: str = "",
) -> float:
    """Rank match highlights & action clips above press conferences and talking heads."""
    owner_clean = (owner or "").lstrip("@").strip().lower()
    broadcaster_mult = 1.25 if owner_clean in PRIORITY_REEL_BROADCASTERS else 1.0
    hl_mult = 1.15 if is_highlight_or_moment else 0.85
    cat_mult = REEL_CATEGORY_MULT.get(str(reel_category or "").strip().lower(), 1.0)
    cap_low = (caption or "").lower()
    action_hits = sum(1 for kw in MATCH_ACTION_KEYWORDS if re.search(rf"\b{re.escape(kw)}\b", cap_low))
    action_mult = min(1.30, 1.0 + (0.08 * action_hits))
    score_mult = 1.0 + (0.8 * max(0.0, min(1.0, float(highlight_score))))
    return round(float(adj_velocity) * score_mult * broadcaster_mult * hl_mult * cat_mult * action_mult, 2)


def run_reels_group(
    *,
    handles: list[str],
    reel_window_mins: int,
    reel_min_age_mins: int,
    rank_by: str,
    provider: str | None,
    publish: bool,
    dry_run: bool,
    max_reels: int = 1,
) -> int:
    effective_max_reels = max(1, max_reels)
    # Lightweight post-reserve guard so Reels can never exhaust 100% of daily IG quota and starve posts
    if publish and not dry_run:
        cap = check_daily_publish_caps("reel")
        if not cap["allowed"]:
            print(f"[watch_ig] REELS {cap['action'].upper()}: {cap['reason']} (skipping cleanly without marking unseen items seen)")
            return 0
        try:
            usage, total = get_quota_status()
            remaining = max(0, total - usage)
            try:
                reserve_pct = max(0.0, min(80.0, float(os.getenv("REEL_QUOTA_RESERVE_PCT", "25") or 25)))
            except ValueError:
                reserve_pct = 25.0
            reserve_slots = max(5, int(total * (reserve_pct / 100.0))) if total > 0 else 0
            reel_stop_at = max(0, total - reserve_slots)
            print(
                f"[watch_ig] Dynamic IG quota before Reels: {usage}/{total} "
                f"(remaining={remaining}, post_reserve={reserve_slots}, stop_at={reel_stop_at}) | caps={cap['counts']}"
            )
            if remaining <= 0 or usage >= total:
                print(f"[watch_ig] QUOTA_EXHAUSTED ({usage}/{total}); stopping Reels cleanly.")
                append_publish_log({
                    "shortcode": None, "type": "reel", "media_kind": "reel", "importance_score": None,
                    "media_id": None, "status": "SKIPPED_QUOTA_EXHAUSTED", "quota": f"{usage}/{total}",
                })
                return 0
            if usage >= reel_stop_at:
                print(
                    f"[watch_ig] SKIPPED_QUOTA_RESERVED_FOR_POSTS "
                    f"(quota_usage={usage}/{total}, reserve={reserve_slots}, stop_at={reel_stop_at})"
                )
                append_publish_log({
                    "shortcode": None, "type": "reel", "media_kind": "reel", "importance_score": None,
                    "media_id": None, "status": "SKIPPED_QUOTA_RESERVED_FOR_POSTS", "quota": f"{usage}/{total}",
                })
                return 0
        except Exception as exc:
            print(f"[watch_ig] WARN: Quota check failed ({redact_secrets(exc, max_len=180)})", file=sys.stderr)

    batch_handles, next_batch_idx = _select_reel_batch(handles)
    print(f"[watch_ig] Reels batch ({len(batch_handles)}/{len(handles)} handles): {batch_handles}")

    used_store = load_used_ig_posts()
    used_set = set(used_store["used_shortcodes"])
    exclude_urls = [str(h.get("url")) for h in used_store.get("history", [])[-30:] if h.get("url")]

    winner_provider = ""
    raw_items: list[dict[str, Any]] = []
    try:
        if provider == "apify_laptime":
            raw_items, billing = fetch_apify_laptime(
                batch_handles, lane="reels", group="reels", only_new=False, return_billing=True
            )
            winner_provider = "apify_laptime"
            print(
                f"[watch_ig] BILLING apify_laptime reels: run_id={billing['run_id']} "
                f"items={billing['item_count']} usageTotalUsd=${billing['usage_total_usd']:.6f} "
                f"estimatedEventUsd=${billing.get('estimated_event_usd', 0.0):.6f}"
            )
        else:
            raw_items, winner_provider = fetch_with_failover(
                batch_handles, lane="reels", group="reels", forced_provider=provider, exclude_urls=exclude_urls
            )
    except Exception as exc:
        print(f"[watch_ig] ALL IG Reel providers failed ({redact_secrets(exc, max_len=180)}). Falling back to YouTube Shorts RSS!", file=sys.stderr)
        if dry_run:
            print("  [dry-run] Would run: python -u pipeline/make_reel_overlay.py (YouTube Shorts RSS fallback)")
            return 0
        rc, _ = _run_streaming([sys.executable, "-u", "pipeline/make_reel_overlay.py"])
        if rc == 0 and publish:
            invoke_publish_ig(OUTPUT_DIR / "reel_overlay.mp4", OUTPUT_DIR / "reel_caption.txt", dry_run=False)
        return 1 if rc == 0 else 0

    now = datetime.now(timezone.utc)
    candidates: list[dict[str, Any]] = []

    for it in raw_items:
        sc = str(it.get("shortcode") or "").strip()
        if not sc or it.get("isPinned") or (sc in used_set and not dry_run):
            continue
        if it.get("isPaidPartnership") or it.get("sponsored"):
            continue
        tb_hit, tb_reason = is_throwback_or_old_news(it.get("caption", ""))
        if tb_hit:
            print(f"[watch_ig] SKIP_OLD_THROWBACK (reel): {sc} (@{it.get('ownerUsername')}) — {tb_reason}")
            if not dry_run:
                save_used_ig_post(sc, {"type": "reel", "group": "reels", "owner": f"@{it.get('ownerUsername') or 'instagram'}", "publish_status": "skipped_old_throwback", "url": it.get("url") or f"https://www.instagram.com/reel/{sc}/", "reason": tb_reason})
            continue

        ok_age, age_reason = is_within_max_age(it.get("timestamp"), reel_window_mins / 60.0, now_utc=now)
        if not ok_age:
            print(f"[watch_ig] {age_reason} (reel): {sc} (@{it.get('ownerUsername')})")
            continue
        dt = parse_timestamp(it.get("timestamp"))
        if dt is None:
            continue
        age_mins = round(max(0.0, (now - dt).total_seconds() / 60.0), 1)
        if age_mins < reel_min_age_mins or age_mins > reel_window_mins:
            continue

        # Fail-closed cricket-only + contextful category allowlist via Vision BEFORE ranking
        verdict = evaluate_reel_with_vision(
            it.get("caption", ""),
            thumbnail_url=it.get("displayUrl") or None,
            use_vision=True,
            owner_handle=str(it.get("ownerUsername") or ""),
        )
        cricket_ok = bool(verdict["is_cricket"])
        cricket_reason = str(verdict["reason"])
        hl_score = float(verdict.get("highlight_score", 0.0))
        is_hl = bool(verdict.get("is_highlight_or_moment", False))

        base_vel = compute_velocity(it, age_mins)
        dur_raw = it.get("duration") or it.get("videoDuration")
        dur_s = float(dur_raw) if dur_raw is not None else None
        dur_ok, adj_vel, dur_note = _apply_duration_quality(base_vel, dur_s)
        if not dur_ok:
            print(f"[watch_ig] Skip Reel {sc}: {dur_note}")
            continue

        rank_score = compute_reel_rank_score(
            adj_velocity=adj_vel,
            owner=str(it.get("ownerUsername") or ""),
            highlight_score=hl_score,
            is_highlight_or_moment=is_hl,
            reel_category=str(verdict.get("reel_category") or ""),
            caption=str(it.get("caption") or ""),
        )

        candidates.append({
            **it,
            "age_mins": age_mins,
            "duration_s": dur_s,
            "duration_note": dur_note,
            "is_cricket": cricket_ok,
            "is_highlight_or_moment": is_hl,
            "highlight_score": hl_score,
            "reel_category": str(verdict.get("reel_category") or ""),
            "featured_entities": list(verdict.get("featured_entities") or []),
            "context_summary": str(verdict.get("context_summary") or ""),
            "cricket_reason": cricket_reason,
            "raw_velocity": base_vel,
            "velocity": adj_vel,
            "rank_score": rank_score,
            "published_ist": format_ist(dt),
        })

    # Rank cricket-only candidates by highlight- & broadcaster-boosted velocity (or newest)
    cricket_only = [c for c in candidates if c["is_cricket"]]
    if rank_by == "velocity":
        cricket_only.sort(key=lambda c: c["rank_score"], reverse=True)
    else:
        cricket_only.sort(key=lambda c: c["age_mins"])

    # Persist all evaluated candidates + batch cursor for auditability & rotation
    REEL_CANDIDATES_PATH.parent.mkdir(parents=True, exist_ok=True)
    REEL_CANDIDATES_PATH.write_text(
        json.dumps({
            "generated_at": now.isoformat(),
            "provider": winner_provider,
            "batch_handles": batch_handles,
            "next_batch_index": next_batch_idx,
            "window_mins": reel_window_mins,
            "min_age_mins": reel_min_age_mins,
            "rank_by": rank_by,
            "candidates": candidates,
            "winner_shortcode": cricket_only[0]["shortcode"] if cricket_only else None,
        }, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    print(f"[watch_ig] Reels via '{winner_provider}': {len(raw_items)} raw -> {len(candidates)} in window -> {len(cricket_only)} cricket-only")
    for c in candidates:
        print(
            f"  shortcode={c['shortcode']} | owner=@{c['ownerUsername']} | age_mins={c['age_mins']} | "
            f"playCount={c['playCount']} | is_cricket={c['is_cricket']} | hl={c['is_highlight_or_moment']}({c['highlight_score']}) | "
            f"rank_score={c['rank_score']} | reason={c['cricket_reason']}"
        )

    if not cricket_only:
        print("[watch_ig] No eligible cricket Reels passed Vision in window. Skipping cleanly.")
        return 0

    winners = cricket_only[:effective_max_reels]
    for w in winners:
        print(
            f"[watch_ig] WINNER REEL: {w['shortcode']} (@{w['ownerUsername']}) | "
            f"age_mins={w['age_mins']} | playCount={w['playCount']} | "
            f"hl_score={w['highlight_score']} | rank_score={w['rank_score']}"
        )

    if dry_run:
        return len(winners)

    published_count = 0
    for idx, winner in enumerate(winners):
        if not winner.get("videoUrl"):
            if winner_provider == "igramapi":
                enriched = enrich_igramapi_media(winner.get("url") or winner["shortcode"])
                if enriched and enriched.get("videoUrl"):
                    winner["videoUrl"] = enriched["videoUrl"]
            elif winner_provider == "scrapeeverything":
                enriched = enrich_scrapeeverything_post(winner.get("url") or winner["shortcode"])
                if enriched and enriched.get("videoUrl"):
                    winner["videoUrl"] = enriched["videoUrl"]

        sc = winner["shortcode"]
        credit = format_source_credit("ig", winner["ownerUsername"] or "instagram")
        ig_url = winner.get("url") or f"https://www.instagram.com/reel/{sc}/"
        video_url = winner.get("videoUrl") or ig_url
        reel_entities_str = ", ".join(winner.get("featured_entities") or [])[:120]
        reel_headline = str(winner.get("context_summary") or winner.get("caption") or "")[:120]

        # Pre-download cross-media / cross-source dedup check (catches same-tick Reel #1 and post<->reel dupes)
        dup_reel_pre = is_duplicate_story(
            str(winner.get("caption") or ""),
            subject_name=reel_entities_str,
            headline=reel_headline,
            media_kind="reel",
        )
        if dup_reel_pre["is_duplicate"]:
            print(f"[watch_ig] {dup_reel_pre['reason']} (pre-download reel={sc} from={credit})")
            save_used_ig_post(sc, {"type": "reel", "group": "reels", "owner": credit, "url": ig_url, "publish_status": "skipped_duplicate_story", "reason": dup_reel_pre["reason"], "ig_media_id": None})
            append_publish_log({"shortcode": sc, "type": "reel", "media_kind": "reel", "importance_score": None, "group": "reels", "provider": winner_provider, "media_id": None, "status": "skipped_duplicate_story", "owner": credit, "source_handle": credit, "url": ig_url, "headline": reel_headline})
            continue

        REELS_DIR.mkdir(parents=True, exist_ok=True)
        out_mp4 = REELS_DIR / f"{sc}.mp4"
        out_txt = REELS_DIR / f"{sc}.txt"

        local_mp4 = download_reel_mp4(video_url, TEMP_DIR / f"{sc}.mp4")
        overlay_cmd = [
            sys.executable, "-u", "pipeline/make_reel_overlay.py",
            "--video", str(local_mp4),
            "--topic", winner.get("caption") or f"Cricket Reel from {credit}",
            "--credit", credit,
            "--source-type", "ig",
            "--output", str(out_mp4),
            "--caption-out", str(out_txt),
        ]
        if winner.get("reel_category"):
            overlay_cmd.extend(["--reel-category", str(winner["reel_category"])])
        if winner.get("featured_entities"):
            overlay_cmd.extend(["--featured-entities", ",".join(winner["featured_entities"])])
        if winner.get("context_summary"):
            overlay_cmd.extend(["--context-summary", str(winner["context_summary"])])
        rc, ov_out = _run_streaming(overlay_cmd)
        if local_mp4.parent == TEMP_DIR and local_mp4.exists():
            local_mp4.unlink(missing_ok=True)
        if rc != 0:
            raise RuntimeError(f"make_reel_overlay.py failed for {sc} (exit {rc})")
        if "SKIP_REASON=reel_too_long" in ov_out:
            print(f"[watch_ig] SKIP Reel {sc}: exceeds 180s cutoff.")
            save_used_ig_post(sc, {"type": "reel", "group": "reels", "owner": credit, "url": ig_url, "publish_status": "skipped_reel_too_long", "ig_media_id": None})
            append_publish_log({"shortcode": sc, "type": "reel", "media_kind": "reel", "importance_score": None, "group": "reels", "provider": winner_provider, "media_id": None, "status": "skipped_reel_too_long", "owner": credit, "source_handle": credit, "url": ig_url})
            continue

        # Pre-upload visual dhash + text dedup (cover + 25%/50%/75% sampled frames)
        cover_jpg = out_mp4.with_name(f"{out_mp4.stem}_cover.jpg")
        reel_hashes: list[str] = []
        if cover_jpg.exists():
            ch = compute_image_dhash(cover_jpg)
            if ch:
                reel_hashes.append(ch)
        for fh in extract_video_frame_dhashes(out_mp4):
            if fh not in reel_hashes:
                reel_hashes.append(fh)

        dup_reel_post = is_duplicate_story(
            str(winner.get("caption") or ""),
            subject_name=reel_entities_str,
            headline=reel_headline,
            media_kind="reel",
            visual_hashes=reel_hashes,
        )
        if dup_reel_post["is_duplicate"]:
            print(f"[watch_ig] {dup_reel_post['reason']} (pre-upload reel={sc} from={credit})")
            save_used_ig_post(sc, {"type": "reel", "group": "reels", "owner": credit, "url": ig_url, "publish_status": "skipped_duplicate_story", "reason": dup_reel_post["reason"], "ig_media_id": None})
            append_publish_log({"shortcode": sc, "type": "reel", "media_kind": "reel", "importance_score": None, "group": "reels", "provider": winner_provider, "media_id": None, "status": "skipped_duplicate_story", "owner": credit, "source_handle": credit, "url": ig_url, "headline": reel_headline, "visual_hashes": reel_hashes})
            continue

        pub_status = "rendered_only"
        media_id = None
        if publish:
            permalink = DEFAULT_PROFILE_URL
            tg_status = "telegram_skipped"
            try:
                raw_status, media_id = invoke_publish_ig(
                    out_mp4,
                    out_txt,
                    meta_path=out_mp4.with_suffix(".meta.json"),
                    dry_run=False,
                )
                if "|" in raw_status:
                    pub_status, permalink = raw_status.split("|", 1)
                else:
                    pub_status = raw_status
            except Exception as exc:
                pub_status = "publish_error"
                print(f"[watch_ig] ERROR publishing Reel {sc}: {redact_secrets(exc, max_len=180)}", file=sys.stderr)
            if media_id:
                tg_res = send_telegram_teaser(
                    media_kind="reel",
                    permalink=permalink,
                    headline=str(winner.get("context_summary") or winner.get("caption") or f"Cricket Reel from {credit}")[:120],
                    context=str(winner.get("context_summary") or ""),
                    image_path=cover_jpg if cover_jpg.exists() else None,
                    importance_score=None,
                )
                tg_status = str(tg_res.get("status") or "telegram_skipped")
                # Record immediately into used_stories + in-memory cache so Reels #2/#3/#4 in the same tick see it
                save_used_story(
                    headline=reel_headline,
                    subject=reel_entities_str,
                    summary=str(winner.get("caption") or "")[:280],
                    source=credit,
                    source_handle=credit,
                    media_kind="reel",
                    visual_hashes=reel_hashes,
                    ref_id=sc,
                )
            append_publish_log({
                "shortcode": sc, "type": "reel", "media_kind": "reel", "importance_score": None,
                "group": "reels", "provider": winner_provider, "media_id": media_id,
                "permalink": permalink if media_id else None, "telegram_status": tg_status,
                "status": pub_status, "owner": credit, "source_handle": credit, "url": ig_url,
                "published_at": datetime.now(timezone.utc).isoformat(),
                "velocity": winner["velocity"], "rank_score": winner["rank_score"], "playCount": winner["playCount"],
                "subject_name": reel_entities_str,
                "headline": reel_headline,
                "caption_excerpt": str(winner.get("caption") or "")[:240],
                "visual_hashes": reel_hashes,
            })

        save_used_ig_post(sc, {
            "type": "reel", "group": "reels", "provider": winner_provider, "owner": credit,
            "published_at": winner.get("timestamp"), "published_ist": winner["published_ist"],
            "url": ig_url, "playCount": winner["playCount"], "velocity": winner["velocity"],
            "rank_score": winner["rank_score"], "publish_status": pub_status, "ig_media_id": media_id,
        })
        published_count += 1
        if publish and pub_status == "published" and idx < len(winners) - 1:
            print("[watch_ig] Pausing 30s between back-to-back Reels...", flush=True)
            time.sleep(30)

    return published_count


def main() -> int:
    parser = argparse.ArgumentParser(description="Split-lane @cricketcodes Instagram watcher & auto-publisher.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="Run a single check and exit.")
    mode.add_argument("--loop", type=int, metavar="MINUTES", help="Poll continuously every N minutes.")
    parser.add_argument("--group", choices=["priority", "official", "reels", "all"], default="priority")
    parser.add_argument("--provider", default=None, help="Force a specific provider adapter (e.g. apify_laptime).")
    parser.add_argument("--max-age-hours", type=int, default=4, help="Max post age in hours (posts lanes, strict default 4h).")
    parser.add_argument("--max-posts", type=int, default=None, help="Optional cap on posts per cycle.")
    parser.add_argument("--reel-window-mins", type=int, default=180, help="Reel lookback window in minutes.")
    parser.add_argument("--reel-min-age-mins", type=int, default=15, help="Minimum Reel age before ranking.")
    parser.add_argument("--max-reels", type=int, default=3, help="Max winning Reels to publish per cycle (default 3).")
    parser.add_argument("--rank-by", choices=["velocity", "newest"], default="velocity")
    parser.add_argument("--only-new", action="store_true", default=None, help="Force onlyNew=true on apify_laptime.")
    parser.add_argument("--publish", action="store_true", help="Auto-publish via pipeline/publish_ig.py.")
    parser.add_argument("--dry-run", action="store_true", help="Fetch and print candidates without rendering or posting.")
    args = parser.parse_args()

    def _run_once() -> None:
        with pipeline_lock(f"watch_ig_{args.group}") as acquired:
            if not acquired:
                return
            handles = load_group_handles(args.group)
            if args.group == "reels":
                run_reels_group(
                    handles=handles,
                    reel_window_mins=args.reel_window_mins,
                    reel_min_age_mins=args.reel_min_age_mins,
                    rank_by=args.rank_by,
                    provider=args.provider,
                    publish=args.publish,
                    dry_run=args.dry_run,
                    max_reels=args.max_reels,
                )
            else:
                run_posts_group(
                    group=args.group,
                    handles=handles,
                    max_age_hours=args.max_age_hours,
                    max_posts=args.max_posts,
                    provider=args.provider,
                    publish=args.publish,
                    dry_run=args.dry_run,
                    only_new=args.only_new,
                )

    if args.loop and args.loop > 0:
        print(f"[watch_ig] Starting loop every {args.loop} min for group '{args.group}'...")
        while True:
            try:
                _run_once()
            except Exception as exc:
                print(f"[watch_ig] ERROR: {redact_secrets(exc, max_len=180)}", file=sys.stderr)
            time.sleep(args.loop * 60)
    else:
        _run_once()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
