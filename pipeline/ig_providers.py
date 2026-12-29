"""Split-lane 10-provider Instagram scraper failover stack (+ apify_default) for @cricketcodes.

Normalizes every adapter output to:
  {
    "provider": str,
    "shortcode": str,
    "url": str,
    "ownerUsername": str,
    "type": "Image" | "Sidecar" | "Video",
    "caption": str,
    "displayUrl": str,
    "videoUrl": str,
    "timestamp": str | None,      # ISO-8601 UTC
    "playCount": int | None,      # NEVER coerced to 0 when missing
    "likeCount": int | None,
    "commentCount": int | None,
    "isPinned": bool,
    "isPaidPartnership": bool,
    "sponsored": bool,
  }

Tracks per-provider daily (UTC) and monthly calls, items, credits, and USD in
output/provider_usage.json, and caches numeric user IDs in config/ig_user_ids.json.
"""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests
from dotenv import load_dotenv

try:
    from pipeline.security import redact_secrets
except ImportError:
    from security import redact_secrets

ROOT_DIR = Path(__file__).resolve().parent.parent
CONFIG_DIR = ROOT_DIR / "config"
OUTPUT_DIR = ROOT_DIR / "output"
USAGE_PATH = OUTPUT_DIR / "provider_usage.json"
USER_IDS_PATH = CONFIG_DIR / "ig_user_ids.json"

load_dotenv(ROOT_DIR / ".env")

DEFAULT_POST_ORDER = [
    "apify_laptime",
    "brightdata",
    "ensembledata",
    "socialapis",
    "hasdata",
    "igramapi",
    "fastsocial",
    "socialfetch",
    "scrapecreators",
    "scrapeeverything",
    "apify_default",
]
DEFAULT_REEL_ORDER = [
    "apify_laptime",
    "ensembledata",
    "socialapis",
    "hasdata",
    "igramapi",
    "fastsocial",
    "socialfetch",
    "scrapecreators",
    "brightdata",
    "scrapeeverything",
]

# Local hard-stop caps (leave safety headroom below free-tier ceilings)
CAP_ENSEMBLEDATA_DAILY_UNITS = 48      # out of 50 daily units
CAP_HASDATA_MONTHLY_CREDITS = 950      # out of 1,000 monthly credits (10/call = 95 calls)
CAP_IGRAMAPI_MONTHLY_CREDITS = 95      # out of 100 monthly credits
CAP_FASTSOCIAL_MONTHLY_CREDITS = 45    # out of 50 monthly credits
CAP_SOCIALFETCH_MONTHLY_CREDITS = 95   # out of 100 monthly credits
CAP_BRIGHTDATA_FREE_TIER_USED = 4800   # out of 5,000 trial credits


class ProviderQuotaError(RuntimeError):
    """Raised on HTTP 402/429, exhausted credits, wrong-domain key, or local hard cap."""


class ProviderUnavailableError(RuntimeError):
    """Raised when a provider key is missing or an upstream endpoint errors cleanly."""


# ---------------------------------------------------------------------------
# Usage Accounting (output/provider_usage.json) & User ID Cache
# ---------------------------------------------------------------------------

def _utc_day() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _utc_month() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m")


def load_usage() -> dict[str, Any]:
    if not USAGE_PATH.exists():
        return {"providers": {}}
    try:
        data = json.loads(USAGE_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {"providers": {}}
    except Exception:
        return {"providers": {}}


def _provider_bucket(store: dict[str, Any], provider: str) -> dict[str, Any]:
    day = _utc_day()
    month = _utc_month()
    providers = store.setdefault("providers", {})
    p = providers.setdefault(provider, {})
    if p.get("day") != day:
        p["day"] = day
        p["daily_calls"] = 0
        p["daily_items"] = 0
        p["daily_credits"] = 0.0
        p["daily_usd"] = 0.0
    if p.get("month") != month:
        p["month"] = month
        p["monthly_calls"] = 0
        p["monthly_items"] = 0
        p["monthly_credits"] = 0.0
        p["monthly_usd"] = 0.0
    return p


def get_provider_usage(provider: str) -> dict[str, Any]:
    store = load_usage()
    return dict(_provider_bucket(store, provider))


def record_usage(
    provider: str,
    *,
    calls: int = 1,
    items: int = 0,
    credits: float = 0.0,
    usd: float = 0.0,
    note: str = "",
) -> None:
    store = load_usage()
    b = _provider_bucket(store, provider)
    b["daily_calls"] = int(b.get("daily_calls", 0)) + calls
    b["daily_items"] = int(b.get("daily_items", 0)) + items
    b["daily_credits"] = round(float(b.get("daily_credits", 0.0)) + credits, 4)
    b["daily_usd"] = round(float(b.get("daily_usd", 0.0)) + usd, 6)
    b["monthly_calls"] = int(b.get("monthly_calls", 0)) + calls
    b["monthly_items"] = int(b.get("monthly_items", 0)) + items
    b["monthly_credits"] = round(float(b.get("monthly_credits", 0.0)) + credits, 4)
    b["monthly_usd"] = round(float(b.get("monthly_usd", 0.0)) + usd, 6)
    b["last_updated"] = datetime.now(timezone.utc).isoformat()
    if note:
        b["last_note"] = note[:200]
    USAGE_PATH.parent.mkdir(parents=True, exist_ok=True)
    USAGE_PATH.write_text(json.dumps(store, indent=2, ensure_ascii=False), encoding="utf-8")


def load_cached_user_id(provider: str, username: str) -> str | None:
    if not USER_IDS_PATH.exists():
        return None
    try:
        data = json.loads(USER_IDS_PATH.read_text(encoding="utf-8"))
        val = (data.get(provider) or {}).get(username.lower())
        return str(val) if val else None
    except Exception:
        return None


def save_cached_user_id(provider: str, username: str, user_id: str) -> None:
    data: dict[str, Any] = {}
    if USER_IDS_PATH.exists():
        try:
            data = json.loads(USER_IDS_PATH.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    data.setdefault(provider, {})[username.lower()] = str(user_id)
    USER_IDS_PATH.parent.mkdir(parents=True, exist_ok=True)
    USER_IDS_PATH.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


# ---------------------------------------------------------------------------
# Routing Order & HTTP Helpers
# ---------------------------------------------------------------------------

def get_provider_order(lane: str) -> list[str]:
    if lane == "reels":
        raw = (os.getenv("REEL_PROVIDER_ORDER") or "").strip()
        default = DEFAULT_REEL_ORDER
    else:
        raw = (os.getenv("POST_PROVIDER_ORDER") or "").strip()
        default = DEFAULT_POST_ORDER
    if raw:
        items = [x.strip() for x in raw.split(",") if x.strip()]
        if items:
            return items
    return list(default)


def _request_with_retry_after(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    params: dict[str, Any] | None = None,
    json_body: Any = None,
    timeout: int = 30,
    provider: str = "provider",
) -> requests.Response:
    for attempt in (1, 2):
        resp = requests.request(
            method,
            url,
            headers=headers,
            params=params,
            json=json_body,
            timeout=timeout,
        )
        if resp.status_code == 429:
            retry_after_raw = resp.headers.get("Retry-After", "").strip()
            try:
                wait_s = float(retry_after_raw)
            except Exception:
                wait_s = 0.0
            if attempt == 1 and 0 < wait_s <= 5.0:
                print(f"[{provider}] HTTP 429; honoring Retry-After={wait_s:.1f}s...", flush=True)
                time.sleep(wait_s)
                continue
            raise ProviderQuotaError(f"{provider}: HTTP 429 rate limited (Retry-After={retry_after_raw or 'none'})")
        if resp.status_code == 402:
            raise ProviderQuotaError(f"{provider}: HTTP 402 quota/credits exhausted")
        return resp
    raise ProviderQuotaError(f"{provider}: HTTP 429 rate limited")


# ---------------------------------------------------------------------------
# Normalization Helpers (NEVER coerce missing counts to 0)
# ---------------------------------------------------------------------------

def _opt_int(val: Any) -> int | None:
    if val is None or val == "" or isinstance(val, bool):
        return None
    try:
        return int(float(val))
    except Exception:
        return None


def _norm_ts(val: Any) -> str | None:
    if val is None or val == "":
        return None
    if isinstance(val, (int, float)):
        v = float(val)
        if v > 1e12:
            v /= 1000.0
        return datetime.fromtimestamp(v, tz=timezone.utc).isoformat()
    s = str(val).strip()
    if s.isdigit():
        v = float(s)
        if v > 1e12:
            v /= 1000.0
        return datetime.fromtimestamp(v, tz=timezone.utc).isoformat()
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if not dt.tzinfo:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    except Exception:
        return s


def _norm_type(raw_type: Any, video_url: str) -> str:
    t = str(raw_type or "").strip().lower()
    if t in {"video", "reel", "reels", "clips", "igtv"} or bool(video_url):
        return "Video"
    if t in {"sidecar", "carousel", "album", "carousel_album"}:
        return "Sidecar"
    return "Image"


def normalize_item(provider: str, raw: dict[str, Any], fallback_owner: str = "") -> dict[str, Any]:
    shortcode = str(
        raw.get("shortCode")
        or raw.get("shortcode")
        or raw.get("code")
        or raw.get("pk")
        or raw.get("id")
        or ""
    ).strip()

    url = str(
        raw.get("url")
        or raw.get("permalink")
        or raw.get("post_url")
        or (f"https://www.instagram.com/p/{shortcode}/" if shortcode else "")
    ).strip()

    owner = (
        raw.get("ownerUsername")
        or raw.get("owner_username")
        or raw.get("username")
        or raw.get("user_posted")
        or (raw.get("owner") or {}).get("username")
        or (raw.get("user") or {}).get("username")
        or fallback_owner
        or ""
    )
    owner = str(owner).lstrip("@").strip()

    # Caption can be string or nested dict {"text": ...}
    cap_raw = raw.get("caption")
    if isinstance(cap_raw, dict):
        caption = str(cap_raw.get("text") or "")
    else:
        caption = str(cap_raw or raw.get("description") or raw.get("text") or "")

    # Display image / first carousel slide
    display_url = str(
        raw.get("displayUrl")
        or raw.get("display_url")
        or raw.get("thumbnail")
        or raw.get("thumbnail_url")
        or raw.get("thumbnailUrl")
        or raw.get("image_url")
        or raw.get("imageUrl")
        or ""
    ).strip()
    if not display_url and isinstance(raw.get("childPosts"), list) and raw["childPosts"]:
        display_url = str((raw["childPosts"][0] or {}).get("displayUrl") or "")
    if not display_url and isinstance(raw.get("images"), list) and raw["images"]:
        first_img = raw["images"][0]
        display_url = str(first_img.get("url") if isinstance(first_img, dict) else first_img or "")

    video_url = str(
        raw.get("videoUrl")
        or raw.get("video_url")
        or raw.get("videoPlayUrl")
        or raw.get("play_url")
        or ""
    ).strip()
    if not video_url and isinstance(raw.get("video_versions"), list) and raw["video_versions"]:
        video_url = str((raw["video_versions"][0] or {}).get("url") or "")

    # Timestamp
    ts = _norm_ts(
        raw.get("timestamp")
        or raw.get("taken_at")
        or raw.get("taken_at_timestamp")
        or raw.get("date_posted")
        or raw.get("created_at")
        or raw.get("published_at")
    )

    # Counts — keep None when missing!
    play_count = _opt_int(
        raw.get("videoPlayCount")
        if raw.get("videoPlayCount") is not None
        else raw.get("playCount")
        if raw.get("playCount") is not None
        else raw.get("play_count")
        if raw.get("play_count") is not None
        else raw.get("videoViewCount")
        if raw.get("videoViewCount") is not None
        else raw.get("video_view_count")
        if raw.get("video_view_count") is not None
        else raw.get("viewCount")
        if raw.get("viewCount") is not None
        else raw.get("views")
        if raw.get("views") is not None
        else raw.get("plays")
    )
    like_count = _opt_int(
        raw.get("likesCount")
        if raw.get("likesCount") is not None
        else raw.get("likeCount")
        if raw.get("likeCount") is not None
        else raw.get("like_count")
        if raw.get("like_count") is not None
        else raw.get("likes")
    )
    comment_count = _opt_int(
        raw.get("commentsCount")
        if raw.get("commentsCount") is not None
        else raw.get("commentCount")
        if raw.get("commentCount") is not None
        else raw.get("comment_count")
        if raw.get("comment_count") is not None
        else raw.get("comments")
    )

    is_pinned = bool(raw.get("isPinned") or raw.get("is_pinned") or False)
    is_paid = bool(
        raw.get("isPaidPartnership")
        or raw.get("is_paid_partnership")
        or raw.get("paidPartnership")
        or False
    )
    labels = raw.get("labels") if isinstance(raw.get("labels"), dict) else {}
    sponsored = bool(labels.get("sponsored") or raw.get("sponsored") or False)

    item_type = _norm_type(
        raw.get("type") or raw.get("postType") or raw.get("media_type") or raw.get("product_type"),
        video_url,
    )

    return {
        "provider": provider,
        "shortcode": shortcode,
        "url": url,
        "ownerUsername": owner,
        "type": item_type,
        "caption": caption.strip(),
        "displayUrl": display_url,
        "videoUrl": video_url,
        "timestamp": ts,
        "playCount": play_count,
        "likeCount": like_count,
        "commentCount": comment_count,
        "isPinned": is_pinned,
        "isPaidPartnership": is_paid,
        "sponsored": sponsored,
    }


def _filter_and_sort_items(items: list[dict[str, Any]], *, skip_pinned: bool = True) -> list[dict[str, Any]]:
    """Drop pinned posts (when skip_pinned=True) and sort newest-first by UTC timestamp."""
    filtered = [it for it in items if not (skip_pinned and it.get("isPinned"))]

    def _sort_key(it: dict[str, Any]) -> float:
        ts = it.get("timestamp")
        if not ts:
            return 0.0
        try:
            dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
            if not dt.tzinfo:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except Exception:
            return 0.0

    filtered.sort(key=_sort_key, reverse=True)
    return filtered


def _extract_list(data: Any) -> list[dict[str, Any]]:
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        for key in ("items", "posts", "reels", "data", "results", "edges", "media"):
            val = data.get(key)
            if isinstance(val, list):
                out: list[dict[str, Any]] = []
                for x in val:
                    if isinstance(x, dict):
                        out.append(x.get("node") if isinstance(x.get("node"), dict) else x)
                return out
            if isinstance(val, dict):
                nested = _extract_list(val)
                if nested:
                    return nested
    return []


# ---------------------------------------------------------------------------
# 1. apify_laptime (laptime~instagram-post-scraper) — with exact run billing
# ---------------------------------------------------------------------------

def fetch_apify_laptime(
    handles: list[str],
    *,
    lane: str = "posts",
    group: str = "priority",
    only_new: bool | None = None,
    return_billing: bool = False,
) -> list[dict[str, Any]] | tuple[list[dict[str, Any]], dict[str, Any]]:
    token = (os.getenv("APIFY_API_TOKEN") or "").strip()
    if not token:
        raise ProviderUnavailableError("APIFY_API_TOKEN not set")

    if lane == "reels":
        only_new_eff = False if only_new is None else bool(only_new)
        newer_than = "4 hours"
        actor_input: dict[str, Any] = {
            "username": handles,
            "resultsLimit": 6,
            "skipPinnedPosts": True,
            "postTypes": ["video"],
            "onlyPostsNewerThan": newer_than,
            "onlyNew": only_new_eff,
        }
    else:
        only_new_eff = False if only_new is None else bool(only_new)
        newer_than = "6 hours"
        actor_input = {
            "username": handles,
            "resultsLimit": 10,
            "skipPinnedPosts": True,
            "onlyPostsNewerThan": newer_than,
            "onlyNew": only_new_eff,
            "monitorName": f"cricketcodes-{group}",
        }

    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    start_resp = _request_with_retry_after(
        "POST",
        "https://api.apify.com/v2/acts/laptime~instagram-post-scraper/runs",
        headers=headers,
        json_body=actor_input,
        params={"waitForFinish": 120},
        timeout=150,
        provider="apify_laptime",
    )
    if not start_resp.ok:
        raise ProviderUnavailableError(
            f"apify_laptime start failed HTTP {start_resp.status_code}: {redact_secrets(start_resp.text, max_len=180)}"
        )
    run_data = (start_resp.json() or {}).get("data") or {}
    run_id = run_data.get("id")
    status = str(run_data.get("status") or "").upper()
    dataset_id = run_data.get("defaultDatasetId")

    # Poll briefly if waitForFinish returned before completion
    deadline = time.monotonic() + 120
    while run_id and status in {"READY", "RUNNING"} and time.monotonic() < deadline:
        time.sleep(3)
        poll = requests.get(
            f"https://api.apify.com/v2/actor-runs/{run_id}",
            headers=headers,
            timeout=20,
        )
        if poll.ok:
            run_data = (poll.json() or {}).get("data") or run_data
            status = str(run_data.get("status") or "").upper()
            dataset_id = run_data.get("defaultDatasetId") or dataset_id

    status_msg = redact_secrets(str(run_data.get("statusMessage") or ""), max_len=140)
    exit_code = run_data.get("exitCode")
    charged_counts = run_data.get("chargedEventCounts") or {}

    if status != "SUCCEEDED":
        err_detail = (
            f"apify_laptime run {run_id} ended with status={status} "
            f"exit_code={exit_code} status_msg={status_msg or 'none'}"
        )
        msg_low = status_msg.lower()
        if any(k in msg_low for k in ("credit", "quota", "limit", "usage", "payment", "exceeded", "billing")):
            raise ProviderQuotaError(err_detail)
        raise ProviderUnavailableError(err_detail)

    usage_usd = float(run_data.get("usageTotalUsd") or 0.0)
    ds_items: list[dict[str, Any]] = []
    if dataset_id:
        ds_resp = requests.get(
            f"https://api.apify.com/v2/datasets/{dataset_id}/items",
            headers=headers,
            params={"clean": "true"},
            timeout=30,
        )
        if ds_resp.ok:
            ds_items = _extract_list(ds_resp.json())
        else:
            print(
                f"[apify_laptime] WARN: dataset fetch HTTP {ds_resp.status_code} for run={run_id}: "
                f"{redact_secrets(ds_resp.text, max_len=140)}",
                file=sys.stderr,
                flush=True,
            )

    normalized_raw = [normalize_item("apify_laptime", r) for r in ds_items]
    normalized = _filter_and_sort_items(normalized_raw, skip_pinned=True)
    pinned_dropped = len(normalized_raw) - len(normalized)
    if len(normalized) == 0:
        if len(ds_items) > 0 and pinned_dropped == len(ds_items):
            empty_reason = "all_items_were_pinned"
        elif only_new_eff:
            empty_reason = "only_new_monitor_returned_0"
        else:
            empty_reason = "actor_returned_0_raw_items"
    else:
        empty_reason = ""

    print(
        f"[apify_laptime] run={run_id} status={status} exit_code={exit_code} "
        f"raw={len(ds_items)} kept={len(normalized)} pinned_dropped={pinned_dropped} "
        f"only_new={only_new_eff} newer_than='{newer_than}' "
        f"charged={charged_counts} usageTotalUsd=${usage_usd:.6f}"
        + (f" status_msg={status_msg}" if status_msg else "")
        + (f" empty_reason={empty_reason}" if empty_reason else ""),
        flush=True,
    )

    estimated_event_usd = round(len(normalized) * 0.00015, 6)
    record_usage(
        "apify_laptime",
        items=len(normalized),
        usd=usage_usd if usage_usd > 0 else estimated_event_usd,
        note=(
            f"run={run_id} lane={lane} group={group} status={status} "
            f"only_new={only_new_eff} raw={len(ds_items)} kept={len(normalized)} "
            f"usageTotalUsd={usage_usd:.6f}"
        ),
    )
    billing = {
        "run_id": run_id,
        "status": status,
        "status_message": status_msg,
        "exit_code": exit_code,
        "usage_total_usd": usage_usd,
        "estimated_event_usd": estimated_event_usd,
        "charged_event_counts": charged_counts,
        "raw_count": len(ds_items),
        "pinned_dropped": pinned_dropped,
        "item_count": len(normalized),
        "empty_reason": empty_reason,
        "only_new": only_new_eff,
        "input": actor_input,
    }
    if return_billing:
        return normalized, billing
    return normalized


# ---------------------------------------------------------------------------
# 2. brightdata (gd_lk5ns7kz21pck8jpis posts / gd_lyclm20il4r5helnj reels)
# ---------------------------------------------------------------------------

def check_brightdata_free_tier() -> dict[str, Any]:
    token = (os.getenv("BRIGHTDATA_API_KEY") or "").strip()
    if not token:
        raise ProviderUnavailableError("BRIGHTDATA_API_KEY not set")
    resp = requests.get(
        "https://api.brightdata.com/trials/free_tier",
        headers={"Authorization": f"Bearer {token}"},
        timeout=20,
    )
    if resp.status_code == 403:
        # Token may lack trials/free_tier scope — fall back to local monthly counter
        return {"fallback_local": True, "http_status": 403, "message": redact_secrets(resp.text, max_len=180)}
    if resp.status_code == 401:
        raise ProviderUnavailableError(f"brightdata auth HTTP 401: {redact_secrets(resp.text, max_len=180)}")
    if resp.status_code == 402:
        raise ProviderQuotaError("brightdata HTTP 402 quota exhausted")
    data = resp.json() if resp.headers.get("Content-Type", "").startswith("application/json") else {"raw": redact_secrets(resp.text, max_len=180)}
    if not resp.ok:
        raise ProviderUnavailableError(f"brightdata free_tier HTTP {resp.status_code}: {redact_secrets(data, max_len=180)}")
    return data if isinstance(data, dict) else {"data": data}


def fetch_brightdata(
    handles: list[str],
    *,
    lane: str = "posts",
    exclude_urls: list[str] | None = None,
    num_of_posts: int | None = None,
) -> list[dict[str, Any]]:
    token = (os.getenv("BRIGHTDATA_API_KEY") or "").strip()
    if not token:
        raise ProviderUnavailableError("BRIGHTDATA_API_KEY not set")

    tier = check_brightdata_free_tier()
    if tier.get("fallback_local"):
        local_used = float(get_provider_usage("brightdata").get("monthly_items", 0))
        print(
            f"[brightdata] WARN: /trials/free_tier returned HTTP 403; "
            f"using local counter ({int(local_used)}/{CAP_BRIGHTDATA_FREE_TIER_USED} records/month).",
            file=sys.stderr,
            flush=True,
        )
        used_credits = local_used
    else:
        used_raw = tier.get("used") or tier.get("credits_used") or (tier.get("usage") or {}).get("used") or 0
        try:
            used_credits = float(used_raw)
        except Exception:
            used_credits = 0.0

    if used_credits >= CAP_BRIGHTDATA_FREE_TIER_USED:
        raise ProviderQuotaError(
            f"brightdata hard cap reached: {used_credits}/{CAP_BRIGHTDATA_FREE_TIER_USED} records/month"
        )

    now = datetime.now(timezone.utc)
    exclude = exclude_urls or []
    if lane == "reels":
        dataset_id = "gd_lyclm20il4r5helnj"
        n_posts = num_of_posts if num_of_posts is not None else 4
        inputs = [
            {
                "url": f"https://www.instagram.com/{h}/",
                "num_of_posts": n_posts,
                "posts_to_not_include": exclude,
            }
            for h in handles
        ]
    else:
        dataset_id = "gd_lk5ns7kz21pck8jpis"
        n_posts = num_of_posts if num_of_posts is not None else 10
        start_s = (now - timedelta(days=1)).strftime("%m-%d-%Y")
        end_s = now.strftime("%m-%d-%Y")
        inputs = [
            {
                "url": f"https://www.instagram.com/{h}/",
                "num_of_posts": n_posts,
                "start_date": start_s,
                "end_date": end_s,
                "posts_to_not_include": exclude,
            }
            for h in handles
        ]

    resp = _request_with_retry_after(
        "POST",
        "https://api.brightdata.com/datasets/v3/scrape",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        params={"dataset_id": dataset_id, "type": "discover_new", "discover_by": "url"},
        json_body={"input": inputs},
        timeout=120,
        provider="brightdata",
    )
    if not resp.ok:
        raise ProviderUnavailableError(f"brightdata HTTP {resp.status_code}: {redact_secrets(resp.text, max_len=180)}")
    raw_items = _extract_list(resp.json()) if resp.text.strip() else []
    normalized = _filter_and_sort_items([normalize_item("brightdata", r) for r in raw_items], skip_pinned=True)
    record_usage("brightdata", items=len(normalized), credits=len(normalized), note=f"dataset={dataset_id}")
    return normalized


# ---------------------------------------------------------------------------
# 3. ensembledata (token query param, cached user_id, 48/50 daily unit cap)
# ---------------------------------------------------------------------------

def reconcile_ensembledata_daily_units(token: str | None = None) -> float | None:
    """Reconcile local daily EnsembleData usage against customer/get-used-units."""
    tok = (token or os.getenv("ENSEMBLEDATA_API_KEY") or "").strip()
    if not tok:
        return None
    day = _utc_day()
    try:
        resp = requests.get(
            "https://ensembledata.com/apis/customer/get-used-units",
            params={"date": day, "token": tok},
            timeout=20,
        )
        if not resp.ok:
            print(
                f"[ensembledata] WARN: get-used-units HTTP {resp.status_code}: "
                f"{redact_secrets(resp.text, max_len=180)}",
                file=sys.stderr,
            )
            return None
        payload = resp.json()
        data = payload.get("data") if isinstance(payload, dict) else None
        raw_used = None
        if isinstance(data, (int, float)):
            raw_used = float(data)
        elif isinstance(data, dict):
            raw_used = (
                data.get("used_units")
                if data.get("used_units") is not None
                else data.get("units_used")
                if data.get("units_used") is not None
                else data.get("total")
            )
        if raw_used is None and isinstance(payload, dict):
            raw_used = payload.get("used_units") or payload.get("units_used")
        if raw_used is None:
            return None
        used_val = round(float(raw_used), 4)
        store = load_usage()
        b = _provider_bucket(store, "ensembledata")
        b["daily_credits"] = used_val
        b["reconciled_at"] = datetime.now(timezone.utc).isoformat()
        USAGE_PATH.parent.mkdir(parents=True, exist_ok=True)
        USAGE_PATH.write_text(json.dumps(store, indent=2, ensure_ascii=False), encoding="utf-8")
        return used_val
    except Exception as exc:
        print(f"[ensembledata] WARN: reconcile failed ({redact_secrets(exc, max_len=180)})", file=sys.stderr)
        return None


def _ensembledata_user_id(handle: str, token: str) -> str:
    cached = load_cached_user_id("ensembledata", handle)
    if cached:
        return cached
    try:
        resp = _request_with_retry_after(
            "GET",
            "https://ensembledata.com/apis/instagram/user/info",
            params={"username": handle, "token": token},
            timeout=25,
            provider="ensembledata",
        )
    except Exception as exc:
        raise ProviderUnavailableError(
            f"ensembledata user/info request failed for {handle}: {redact_secrets(exc, max_len=180)}"
        ) from None
    if not resp.ok:
        raise ProviderUnavailableError(
            f"ensembledata user/info HTTP {resp.status_code}: {redact_secrets(resp.text, max_len=180)}"
        )
    data = resp.json()
    raw_units = data.get("units_charged") if isinstance(data, dict) else None
    units = float(raw_units) if raw_units is not None else 3.0
    record_usage("ensembledata", credits=units, note="user/info")
    uid = str(
        ((data.get("data") or {}).get("id"))
        or ((data.get("data") or {}).get("pk"))
        or ((data.get("data") or {}).get("user") or {}).get("id")
        or ""
    ).strip()
    if not uid:
        raise ProviderUnavailableError(f"ensembledata missing user_id for {handle}")
    save_cached_user_id("ensembledata", handle, uid)
    return uid


def fetch_ensembledata(handles: list[str], *, lane: str = "posts") -> list[dict[str, Any]]:
    token = (os.getenv("ENSEMBLEDATA_API_KEY") or "").strip()
    if not token:
        raise ProviderUnavailableError("ENSEMBLEDATA_API_KEY not set")

    reconcile_ensembledata_daily_units(token)
    usage = get_provider_usage("ensembledata")
    if float(usage.get("daily_credits", 0.0)) >= CAP_ENSEMBLEDATA_DAILY_UNITS:
        raise ProviderQuotaError(
            f"ensembledata local daily cap reached ({usage.get('daily_credits')}/{CAP_ENSEMBLEDATA_DAILY_UNITS} units)"
        )

    endpoint = (
        "https://ensembledata.com/apis/instagram/user/reels"
        if lane == "reels"
        else "https://ensembledata.com/apis/instagram/user/posts"
    )
    items: list[dict[str, Any]] = []
    for handle in handles:
        uid = _ensembledata_user_id(handle, token)
        usage = get_provider_usage("ensembledata")
        if float(usage.get("daily_credits", 0.0)) >= CAP_ENSEMBLEDATA_DAILY_UNITS:
            raise ProviderQuotaError("ensembledata local daily cap reached mid-batch")
        params: dict[str, Any] = {
            "user_id": uid,
            "depth": 1,
            "chunk_size": 4 if lane == "reels" else 10,
            "token": token,
        }
        if lane == "reels":
            params["include_feed_video"] = False
        try:
            resp = _request_with_retry_after("GET", endpoint, params=params, timeout=30, provider="ensembledata")
        except Exception as exc:
            raise ProviderUnavailableError(
                f"ensembledata request failed for {handle}: {redact_secrets(exc, max_len=180)}"
            ) from None
        if not resp.ok:
            raise ProviderUnavailableError(
                f"ensembledata HTTP {resp.status_code}: {redact_secrets(resp.text, max_len=180)}"
            )
        data = resp.json()
        raw_list = _extract_list(data.get("data") if isinstance(data, dict) else data)
        raw_units = data.get("units_charged") if isinstance(data, dict) else None
        units = float(raw_units) if raw_units is not None else float(max(1, len(raw_list)))
        items.extend(normalize_item("ensembledata", r, fallback_owner=handle) for r in raw_list)
        record_usage("ensembledata", items=len(raw_list), credits=units, note=f"{lane}:{handle}")
    return _filter_and_sort_items(items, skip_pinned=True)


# ---------------------------------------------------------------------------
# 4. socialapis (x-api-token, long user_id cache, full_details=false)
# ---------------------------------------------------------------------------

def _socialapis_user_id(handle: str, token: str) -> str:
    cached = load_cached_user_id("socialapis", handle)
    if cached:
        return cached
    resp = _request_with_retry_after(
        "GET",
        "https://api.socialapis.io/instagram/user/id",
        headers={"x-api-token": token},
        params={"username": handle},
        timeout=25,
        provider="socialapis",
    )
    if not resp.ok:
        raise ProviderUnavailableError(f"socialapis user/id HTTP {resp.status_code}: {redact_secrets(resp.text, max_len=180)}")
    data = resp.json()
    record_usage("socialapis", credits=1, note=f"user/id:{handle}")
    uid = str(data.get("user_id") or data.get("id") or (data.get("data") or {}).get("user_id") or "").strip()
    if not uid:
        raise ProviderUnavailableError(f"socialapis missing long user_id for {handle}")
    save_cached_user_id("socialapis", handle, uid)
    return uid


def fetch_socialapis(handles: list[str], *, lane: str = "posts") -> list[dict[str, Any]]:
    token = (os.getenv("SOCIALAPIS_API_KEY") or "").strip()
    if not token:
        raise ProviderUnavailableError("SOCIALAPIS_API_KEY not set")

    items: list[dict[str, Any]] = []
    for handle in handles:
        uid = _socialapis_user_id(handle, token)
        if lane == "reels":
            url = "https://api.socialapis.io/instagram/profile/reels"
            params: dict[str, Any] = {"user_id": uid}
        else:
            url = "https://api.socialapis.io/instagram/profile/posts"
            params = {"user_id": uid, "full_details": "false"}  # ALWAYS 1 credit!
        resp = _request_with_retry_after(
            "GET", url, headers={"x-api-token": token}, params=params, timeout=30, provider="socialapis"
        )
        if not resp.ok:
            raise ProviderUnavailableError(f"socialapis HTTP {resp.status_code}: {redact_secrets(resp.text, max_len=180)}")
        raw_list = _extract_list(resp.json())
        items.extend(normalize_item("socialapis", r, fallback_owner=handle) for r in raw_list)
        record_usage("socialapis", items=len(raw_list), credits=1, note=f"{lane}:{handle}")
    return items


# ---------------------------------------------------------------------------
# 5. hasdata (HASHDATA_API_KEY / HASDATA_API_KEY, 10 credits/call, 950/1000 cap)
# ---------------------------------------------------------------------------

def fetch_hasdata(handles: list[str], *, lane: str = "posts") -> list[dict[str, Any]]:
    token = (os.getenv("HASHDATA_API_KEY") or os.getenv("HASDATA_API_KEY") or "").strip()
    if not token:
        raise ProviderUnavailableError("HASHDATA_API_KEY/HASDATA_API_KEY not set")

    usage = get_provider_usage("hasdata")
    if float(usage.get("monthly_credits", 0.0)) >= CAP_HASDATA_MONTHLY_CREDITS:
        raise ProviderQuotaError(
            f"hasdata local monthly cap reached ({usage.get('monthly_credits')}/{CAP_HASDATA_MONTHLY_CREDITS})"
        )

    url = (
        "https://api.hasdata.com/scrape/instagram/reels"
        if lane == "reels"
        else "https://api.hasdata.com/scrape/instagram/posts"
    )
    limit = 12 if lane == "reels" else 10
    items: list[dict[str, Any]] = []
    for handle in handles:
        usage = get_provider_usage("hasdata")
        if float(usage.get("monthly_credits", 0.0)) + 10 > CAP_HASDATA_MONTHLY_CREDITS:
            raise ProviderQuotaError("hasdata local monthly cap reached before call")
        resp = _request_with_retry_after(
            "GET",
            url,
            headers={"x-api-key": token},
            params={"handle": handle, "limit": limit},
            timeout=35,
            provider="hasdata",
        )
        if not resp.ok:
            raise ProviderUnavailableError(f"hasdata HTTP {resp.status_code}: {redact_secrets(resp.text, max_len=180)}")
        raw_list = _extract_list(resp.json())
        items.extend(normalize_item("hasdata", r, fallback_owner=handle) for r in raw_list)
        record_usage("hasdata", items=len(raw_list), credits=10, note=f"{lane}:{handle}")
    return items


# ---------------------------------------------------------------------------
# 6. igramapi (Bearer, X-Credits-Remaining, 95/100 cap, /v1/media enrich)
# ---------------------------------------------------------------------------

def fetch_igramapi(handles: list[str], *, lane: str = "posts") -> list[dict[str, Any]]:
    token = (os.getenv("IGRAM_API_KEY") or "").strip()
    if not token:
        raise ProviderUnavailableError("IGRAM_API_KEY not set")

    usage = get_provider_usage("igramapi")
    if float(usage.get("monthly_credits", 0.0)) >= CAP_IGRAMAPI_MONTHLY_CREDITS:
        raise ProviderQuotaError(
            f"igramapi local monthly cap reached ({usage.get('monthly_credits')}/{CAP_IGRAMAPI_MONTHLY_CREDITS})"
        )

    suffix = "reels" if lane == "reels" else "posts"
    items: list[dict[str, Any]] = []
    for handle in handles:
        resp = _request_with_retry_after(
            "GET",
            f"https://api.igramapi.com/v1/profiles/{handle}/{suffix}",
            headers={"Authorization": f"Bearer {token}"},
            timeout=30,
            provider="igramapi",
        )
        rem_hdr = resp.headers.get("X-Credits-Remaining", "")
        if not resp.ok:
            raise ProviderUnavailableError(f"igramapi HTTP {resp.status_code}: {redact_secrets(resp.text, max_len=180)}")
        raw_list = _extract_list(resp.json())
        items.extend(normalize_item("igramapi", r, fallback_owner=handle) for r in raw_list)
        record_usage("igramapi", items=len(raw_list), credits=1, note=f"rem={rem_hdr}")
        if rem_hdr.isdigit() and int(rem_hdr) <= 5:
            print(f"[igramapi] WARN: X-Credits-Remaining={rem_hdr}", file=sys.stderr)
    return items


def enrich_igramapi_media(url_or_shortcode: str) -> dict[str, Any] | None:
    token = (os.getenv("IGRAM_API_KEY") or "").strip()
    if not token:
        return None
    usage = get_provider_usage("igramapi")
    if float(usage.get("monthly_credits", 0.0)) >= CAP_IGRAMAPI_MONTHLY_CREDITS:
        return None
    resp = _request_with_retry_after(
        "GET",
        "https://api.igramapi.com/v1/media",
        headers={"Authorization": f"Bearer {token}"},
        params={"url": url_or_shortcode},
        timeout=25,
        provider="igramapi",
    )
    if not resp.ok:
        return None
    record_usage("igramapi", items=1, credits=1, note="enrich:v1/media")
    data = resp.json()
    return normalize_item("igramapi", data.get("data") if isinstance(data.get("data"), dict) else data)


# ---------------------------------------------------------------------------
# 7. fastsocial (X-API-Key, meta.credits_remaining, 45/50 cap, meta.cache)
# ---------------------------------------------------------------------------

def fetch_fastsocial(handles: list[str], *, lane: str = "posts") -> list[dict[str, Any]]:
    token = (os.getenv("FASTSOCIAL_API_KEY") or "").strip()
    if not token:
        raise ProviderUnavailableError("FASTSOCIAL_API_KEY not set")

    usage = get_provider_usage("fastsocial")
    if float(usage.get("monthly_credits", 0.0)) >= CAP_FASTSOCIAL_MONTHLY_CREDITS:
        raise ProviderQuotaError(
            f"fastsocial local monthly cap reached ({usage.get('monthly_credits')}/{CAP_FASTSOCIAL_MONTHLY_CREDITS})"
        )

    url = (
        "https://data.fastsocial.co/v1/reels"
        if lane == "reels"
        else "https://data.fastsocial.co/v1/posts"
    )
    items: list[dict[str, Any]] = []
    for handle in handles:
        resp = _request_with_retry_after(
            "GET",
            url,
            headers={"X-API-Key": token},
            params={"username": handle},
            timeout=30,
            provider="fastsocial",
        )
        if not resp.ok:
            raise ProviderUnavailableError(f"fastsocial HTTP {resp.status_code}: {redact_secrets(resp.text, max_len=180)}")
        payload = resp.json()
        meta = payload.get("meta") if isinstance(payload, dict) else {}
        cache_state = meta.get("cache", "")
        rem = meta.get("credits_remaining")
        if cache_state:
            print(f"[fastsocial] cache={cache_state} credits_remaining={rem}", flush=True)
        if rem is not None and float(rem) <= 5:
            record_usage("fastsocial", items=0, credits=1, note=f"low_credits={rem} cache={cache_state}")
            raise ProviderQuotaError(f"fastsocial credits_remaining={rem} (<=5 safety floor)")
        raw_list = _extract_list(payload)
        items.extend(normalize_item("fastsocial", r, fallback_owner=handle) for r in raw_list)
        record_usage("fastsocial", items=len(raw_list), credits=1, note=f"cache={cache_state} rem={rem}")
    return items


# ---------------------------------------------------------------------------
# 8. socialfetch (SOCIALFETCHER_API_KEY, labels=true, 95/100 cap)
# ---------------------------------------------------------------------------

def fetch_socialfetch(handles: list[str], *, lane: str = "posts") -> list[dict[str, Any]]:
    token = (os.getenv("SOCIALFETCHER_API_KEY") or "").strip()
    if not token:
        raise ProviderUnavailableError("SOCIALFETCHER_API_KEY not set")

    usage = get_provider_usage("socialfetch")
    if float(usage.get("monthly_credits", 0.0)) >= CAP_SOCIALFETCH_MONTHLY_CREDITS:
        raise ProviderQuotaError(
            f"socialfetch local monthly cap reached ({usage.get('monthly_credits')}/{CAP_SOCIALFETCH_MONTHLY_CREDITS})"
        )

    tab = "reels" if lane == "reels" else "posts"
    items: list[dict[str, Any]] = []
    for handle in handles:
        resp = _request_with_retry_after(
            "GET",
            f"https://api.socialfetch.dev/v2/instagram/profiles/{handle}/media",
            headers={"x-api-key": token},
            params={"tab": tab, "labels": "true"},
            timeout=30,
            provider="socialfetch",
        )
        if resp.status_code in {401, 403}:
            raise ProviderQuotaError(
                f"socialfetch HTTP {resp.status_code} (key invalid or belongs to different domain): {redact_secrets(resp.text, max_len=180)}"
            )
        if not resp.ok:
            raise ProviderUnavailableError(f"socialfetch HTTP {resp.status_code}: {redact_secrets(resp.text, max_len=180)}")
        raw_list = _extract_list(resp.json())
        items.extend(normalize_item("socialfetch", r, fallback_owner=handle) for r in raw_list)
        record_usage("socialfetch", items=len(raw_list), credits=1, note=f"{tab}:{handle}")
    return items


# ---------------------------------------------------------------------------
# 9. scrapecreators (reserve pool; checks credit-balance first)
# ---------------------------------------------------------------------------

def check_scrapecreators_balance() -> dict[str, Any]:
    token = (os.getenv("SCRAPECREATORS_API_KEY") or "").strip()
    if not token:
        raise ProviderUnavailableError("SCRAPECREATORS_API_KEY not set")
    resp = requests.get(
        "https://api.scrapecreators.com/v1/account/credit-balance",
        headers={"x-api-key": token},
        timeout=20,
    )
    if resp.status_code == 402:
        raise ProviderQuotaError("scrapecreators HTTP 402 balance exhausted")
    if not resp.ok:
        raise ProviderUnavailableError(f"scrapecreators balance HTTP {resp.status_code}: {redact_secrets(resp.text, max_len=180)}")
    return resp.json()


def fetch_scrapecreators(handles: list[str], *, lane: str = "posts") -> list[dict[str, Any]]:
    token = (os.getenv("SCRAPECREATORS_API_KEY") or "").strip()
    if not token:
        raise ProviderUnavailableError("SCRAPECREATORS_API_KEY not set")

    bal = check_scrapecreators_balance()
    rem = bal.get("creditCount") or bal.get("credits") or bal.get("balance")
    if rem is not None and float(rem) <= 0:
        raise ProviderQuotaError(f"scrapecreators credit balance exhausted: {bal}")

    items: list[dict[str, Any]] = []
    for handle in handles:
        params: dict[str, Any] = {"handle": handle, "region": "IN"}
        if lane == "reels":
            params["require_play_counts"] = "true"
        resp = _request_with_retry_after(
            "GET",
            "https://api.scrapecreators.com/v2/instagram/user/posts",
            headers={"x-api-key": token},
            params=params,
            timeout=30,
            provider="scrapecreators",
        )
        if not resp.ok:
            raise ProviderUnavailableError(f"scrapecreators HTTP {resp.status_code}: {redact_secrets(resp.text, max_len=180)}")
        raw_list = _extract_list(resp.json())
        items.extend(normalize_item("scrapecreators", r, fallback_owner=handle) for r in raw_list)
        record_usage("scrapecreators", items=len(raw_list), credits=1, note=f"{lane}:{handle} bal={rem}")
    return items


# ---------------------------------------------------------------------------
# 10. scrapeeverything (POST /photos|/reels = 2 cr, /post enrich = 1 cr)
# ---------------------------------------------------------------------------

def fetch_scrapeeverything(handles: list[str], *, lane: str = "posts") -> list[dict[str, Any]]:
    token = (os.getenv("SCRAPEEVERYTHING_API_KEY") or "").strip()
    if not token:
        raise ProviderUnavailableError("SCRAPEEVERYTHING_API_KEY not set")

    endpoint = (
        "https://api.scrapeeverything.com/v1/instagram/reels"
        if lane == "reels"
        else "https://api.scrapeeverything.com/v1/instagram/photos"
    )
    items: list[dict[str, Any]] = []
    for handle in handles:
        resp = _request_with_retry_after(
            "POST",
            endpoint,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            json_body={"username": handle},
            timeout=35,
            provider="scrapeeverything",
        )
        if not resp.ok:
            raise ProviderUnavailableError(f"scrapeeverything HTTP {resp.status_code}: {redact_secrets(resp.text, max_len=180)}")
        payload = resp.json()
        meta = payload.get("meta") if isinstance(payload, dict) else {}
        charged = float(meta.get("credits_charged") or 2)
        print(f"[scrapeeverything] meta.credits_charged={charged}", flush=True)
        raw_list = _extract_list(payload)
        items.extend(normalize_item("scrapeeverything", r, fallback_owner=handle) for r in raw_list)
        record_usage("scrapeeverything", items=len(raw_list), credits=charged, note=f"{lane}:{handle}")
    return items


def enrich_scrapeeverything_post(url_or_shortcode: str) -> dict[str, Any] | None:
    token = (os.getenv("SCRAPEEVERYTHING_API_KEY") or "").strip()
    if not token:
        return None
    url = url_or_shortcode if url_or_shortcode.startswith("http") else f"https://www.instagram.com/p/{url_or_shortcode}/"
    resp = _request_with_retry_after(
        "POST",
        "https://api.scrapeeverything.com/v1/instagram/post",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        json_body={"url": url},
        timeout=30,
        provider="scrapeeverything",
    )
    if not resp.ok:
        return None
    payload = resp.json()
    meta = payload.get("meta") if isinstance(payload, dict) else {}
    charged = float(meta.get("credits_charged") or 1)
    print(f"[scrapeeverything] enrich post meta.credits_charged={charged}", flush=True)
    record_usage("scrapeeverything", items=1, credits=charged, note="enrich:post")
    raw = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    return normalize_item("scrapeeverything", raw)


# ---------------------------------------------------------------------------
# 11. apify_default (existing apify~instagram-scraper fallback)
# ---------------------------------------------------------------------------

def fetch_apify_default(handles: list[str], *, lane: str = "posts") -> list[dict[str, Any]]:
    token = (os.getenv("APIFY_API_TOKEN") or "").strip()
    if not token:
        raise ProviderUnavailableError("APIFY_API_TOKEN not set")
    payload = {
        "directUrls": [f"https://www.instagram.com/{h}/" for h in handles],
        "resultsType": "reels" if lane == "reels" else "posts",
        "resultsLimit": 4 if lane == "reels" else 10,
        "skipPinnedPosts": True,
        "onlyPostsNewerThan": "2 hours" if lane == "reels" else "6 hours",
    }
    resp = _request_with_retry_after(
        "POST",
        "https://api.apify.com/v2/acts/apify~instagram-scraper/run-sync-get-dataset-items",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        json_body=payload,
        timeout=180,
        provider="apify_default",
    )
    if not resp.ok:
        raise ProviderUnavailableError(f"apify_default HTTP {resp.status_code}: {redact_secrets(resp.text, max_len=180)}")
    raw_items = _extract_list(resp.json())
    normalized = [normalize_item("apify_default", r) for r in raw_items]
    record_usage("apify_default", items=len(normalized), note=f"lane={lane}")
    return normalized


# ---------------------------------------------------------------------------
# Unified Dispatcher
# ---------------------------------------------------------------------------

ADAPTERS = {
    "apify_laptime": fetch_apify_laptime,
    "brightdata": fetch_brightdata,
    "ensembledata": fetch_ensembledata,
    "socialapis": fetch_socialapis,
    "hasdata": fetch_hasdata,
    "igramapi": fetch_igramapi,
    "fastsocial": fetch_fastsocial,
    "socialfetch": fetch_socialfetch,
    "scrapecreators": fetch_scrapecreators,
    "scrapeeverything": fetch_scrapeeverything,
    "apify_default": fetch_apify_default,
}


def fetch_with_failover(
    handles: list[str],
    *,
    lane: str = "posts",
    group: str = "priority",
    forced_provider: str | None = None,
    only_new: bool | None = None,
    exclude_urls: list[str] | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """Fetch normalized items across the split-lane failover chain.

    Returns (items, winning_provider_name).

    Empty-result safeguard:
      When a provider returns 0 items across >=2 handles, treat it as a soft miss
      (if IG_FAILOVER_ON_EMPTY=true, default) and try up to
      IG_EMPTY_FALLBACK_MAX_PROVIDERS (default 2) additional providers instead of
      stopping immediately or burning all 10 quotas on a quiet window.
    """
    order = [forced_provider] if forced_provider else get_provider_order(lane)
    errors: list[str] = []
    failover_on_empty = (os.getenv("IG_FAILOVER_ON_EMPTY", "true").strip().lower() not in {"0", "false", "no", "off"})
    retry_apify_no_only_new = (
        os.getenv("IG_APIFY_RETRY_WITHOUT_ONLY_NEW", "true").strip().lower()
        not in {"0", "false", "no", "off"}
    )
    try:
        max_empty_fallbacks = max(0, int(os.getenv("IG_EMPTY_FALLBACK_MAX_PROVIDERS", "2")))
    except ValueError:
        max_empty_fallbacks = 2

    empty_attempts = 0
    last_empty_provider = ""

    for name in order:
        fn = ADAPTERS.get(name)
        if not fn:
            errors.append(f"{name}: unknown provider")
            continue
        try:
            print(f"[ig_providers] Trying '{name}' (lane={lane}, group={group}, handles={handles})...", flush=True)
            empty_reason = ""
            if name == "apify_laptime":
                res = fn(handles, lane=lane, group=group, only_new=only_new, return_billing=True)
                if isinstance(res, tuple):
                    items, billing = res
                    empty_reason = str(billing.get("empty_reason") or "")
                else:
                    items = res
                    billing = {}
                # Single sanity check if persistent onlyNew monitor returned 0 across >=2 handles
                if (
                    len(items) == 0
                    and retry_apify_no_only_new
                    and lane == "posts"
                    and len(handles) >= 2
                    and billing.get("only_new") is True
                ):
                    print(
                        f"[ig_providers] Sanity check: 'apify_laptime' returned 0 with onlyNew=True "
                        f"({empty_reason or 'empty'}); retrying once with only_new=False...",
                        flush=True,
                    )
                    res2 = fn(handles, lane=lane, group=group, only_new=False, return_billing=True)
                    if isinstance(res2, tuple):
                        items, billing2 = res2
                        empty_reason = str(billing2.get("empty_reason") or empty_reason)
                    else:
                        items = res2
            elif name == "brightdata":
                items = fn(handles, lane=lane, exclude_urls=exclude_urls)
            else:
                items = fn(handles, lane=lane)
            items = _filter_and_sort_items(items, skip_pinned=True)
            if len(items) > 0:
                print(f"[ig_providers] Success with '{name}' -> {len(items)} item(s)", flush=True)
                return items, name

            # 0 items returned
            if failover_on_empty and not forced_provider and len(handles) >= 2:
                empty_attempts += 1
                last_empty_provider = name
                reason_tag = empty_reason or "returned_0_items"
                print(
                    f"[ig_providers] SOFT MISS '{name}' -> 0 item(s) across {len(handles)} handles "
                    f"({reason_tag}); empty_attempt={empty_attempts}/{max_empty_fallbacks + 1}",
                    flush=True,
                )
                if empty_attempts <= max_empty_fallbacks:
                    continue
                print(
                    f"[ig_providers] Reached IG_EMPTY_FALLBACK_MAX_PROVIDERS={max_empty_fallbacks}; "
                    f"accepting 0 items cleanly (last='{name}').",
                    flush=True,
                )
                return [], name

            print(f"[ig_providers] Success with '{name}' -> 0 item(s)", flush=True)
            return items, name
        except ProviderQuotaError as exc:
            safe_exc = redact_secrets(exc, max_len=180)
            print(f"[ig_providers] QUOTA/LIMIT FAILOVER from '{name}': {safe_exc}", file=sys.stderr, flush=True)
            errors.append(f"{name}: {safe_exc}")
        except ProviderUnavailableError as exc:
            safe_exc = redact_secrets(exc, max_len=180)
            print(f"[ig_providers] UNAVAILABLE '{name}': {safe_exc}", file=sys.stderr, flush=True)
            errors.append(f"{name}: {safe_exc}")
        except Exception as exc:
            safe_exc = redact_secrets(exc, max_len=180)
            print(f"[ig_providers] ERROR '{name}': {safe_exc}", file=sys.stderr, flush=True)
            errors.append(f"{name}: {safe_exc}")

    if last_empty_provider:
        print(
            f"[ig_providers] No fallback yielded items after soft miss on '{last_empty_provider}'; "
            f"returning 0 items cleanly.",
            flush=True,
        )
        return [], last_empty_provider

    raise RuntimeError(f"All {lane} providers failed: {' | '.join(errors)}")
