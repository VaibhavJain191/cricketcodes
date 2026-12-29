"""Editorial importance gate and rolling 24h publish cap / spacing enforcement.

Reads editable entity lists from config/priority_entities.json.
Defaults to uncapped API-quota-only live-match throughput via env switches:
  - ENFORCE_DAILY_CAPS=false       (false = governed only by live IG content_publishing_limit)
  - ENFORCE_IMPORTANCE_GATE=false  (false = never block/skip stories on importance score or LLM errors)
  - MAX_DAILY_POSTS=0              (0 = unlimited)
  - MAX_DAILY_REELS=0              (0 = unlimited)
  - MAX_DAILY_TOTAL=0              (0 = unlimited)
  - MAX_BREAKING_BONUS=2           (used only when ENFORCE_DAILY_CAPS=true and caps > 0)
  - MIN_POST_GAP_MINS=0
  - MIN_REEL_GAP_MINS=0
  - MIN_GLOBAL_GAP_MINS=0
  - MIN_BREAKING_GAP_MINS=0
  - MIN_IMPORTANCE_SCORE=7         (used only when ENFORCE_IMPORTANCE_GATE=true)
"""

from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
ENTITIES_PATH = ROOT_DIR / "config" / "priority_entities.json"
PUBLISH_LOG_PATH = ROOT_DIR / "output" / "publish_log.jsonl"

LITE_FIRST_MODELS = ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]

try:
    from pipeline.llm_client import call_llm_json
    from pipeline.security import redact_secrets
except ImportError:
    from llm_client import call_llm_json
    from security import redact_secrets


def _env_int(name: str, default: int) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = (os.getenv(name) or "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def get_cap_config() -> dict[str, Any]:
    return {
        "enforce_daily_caps": _env_bool("ENFORCE_DAILY_CAPS", False),
        "enforce_importance_gate": _env_bool("ENFORCE_IMPORTANCE_GATE", False),
        "max_daily_posts": _env_int("MAX_DAILY_POSTS", 0),
        "max_daily_reels": _env_int("MAX_DAILY_REELS", 0),
        "max_daily_total": _env_int("MAX_DAILY_TOTAL", 0),
        "max_breaking_bonus": _env_int("MAX_BREAKING_BONUS", 2),
        "min_post_gap_mins": _env_int("MIN_POST_GAP_MINS", 0),
        "min_reel_gap_mins": _env_int("MIN_REEL_GAP_MINS", 0),
        "min_global_gap_mins": _env_int("MIN_GLOBAL_GAP_MINS", 0),
        "min_breaking_gap_mins": _env_int("MIN_BREAKING_GAP_MINS", 0),
        "min_importance_score": _env_int("MIN_IMPORTANCE_SCORE", 7),
    }


def load_priority_entities() -> dict[str, Any]:
    if not ENTITIES_PATH.exists():
        return {
            "tier1_players": [],
            "player_aliases": {},
            "tier1_teams": [],
            "tier1_franchises": [],
            "tier1_boards": [],
            "tier1_events": [],
            "verified_reel_accounts": [],
            "low_value_patterns": [],
        }
    try:
        return json.loads(ENTITIES_PATH.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"[importance_gate] WARN: Failed to load {ENTITIES_PATH.name}: {redact_secrets(exc, max_len=140)}", file=sys.stderr)
        return {}


def _match_terms(text: str, terms: list[str]) -> list[str]:
    blob = text or ""
    hits: list[str] = []
    seen: set[str] = set()
    for term in terms:
        t = str(term).strip()
        if not t:
            continue
        # Use case-sensitive word match for short 2-3 letter uppercase acronyms (CA, MI, DC, RR, IND, etc.)
        if len(t) <= 3 and t.isupper():
            pat = rf"(?<![A-Za-z]){re.escape(t)}(?![A-Za-z])"
            flags = 0
        else:
            pat = rf"(?<![A-Za-z]){re.escape(t)}(?![A-Za-z])"
            flags = re.IGNORECASE
        if re.search(pat, blob, flags=flags) and t.lower() not in seen:
            seen.add(t.lower())
            hits.append(t)
    return hits


def match_priority_entities(text: str) -> dict[str, Any]:
    """Fast local Tier-1 entity and low-value pattern matcher."""
    cfg = load_priority_entities()
    players = _match_terms(text, cfg.get("tier1_players") or [])
    aliases = cfg.get("player_aliases") or {}
    if isinstance(aliases, dict):
        for alias, canonical in aliases.items():
            if _match_terms(text, [alias]) and canonical not in players:
                players.append(str(canonical))
    teams = _match_terms(text, cfg.get("tier1_teams") or [])
    franchises = _match_terms(text, cfg.get("tier1_franchises") or [])
    boards = _match_terms(text, cfg.get("tier1_boards") or [])
    events = _match_terms(text, cfg.get("tier1_events") or [])

    lower = (text or "").lower()
    low_hits = [str(p) for p in (cfg.get("low_value_patterns") or []) if str(p).lower() in lower]
    has_tier1 = bool(players or teams or franchises or boards or events)
    return {
        "players": players,
        "teams": teams,
        "franchises": franchises,
        "boards": boards,
        "events": events,
        "low_value_hits": low_hits,
        "has_tier1_entity": has_tier1,
    }


def is_verified_reel_account(owner: str) -> bool:
    cfg = load_priority_entities()
    allowed = {str(h).lstrip("@").strip().lower() for h in (cfg.get("verified_reel_accounts") or [])}
    return (owner or "").lstrip("@").strip().lower() in allowed


def _call_lite_gemini_json(system_prompt: str, user_prompt: str, *, timeout: int = 20) -> dict[str, Any]:
    """Prefer high-limit 500-RPD Lite models explicitly without altering caller env."""
    prev = os.environ.get("GEMINI_MODELS")
    try:
        cur_models = [m.strip() for m in (prev or "").split(",") if m.strip()]
        ordered = list(LITE_FIRST_MODELS) + [m for m in cur_models if m not in LITE_FIRST_MODELS]
        os.environ["GEMINI_MODELS"] = ",".join(ordered)
        return call_llm_json(
            system_prompt,
            user_prompt,
            provider="gemini",
            temperature=0.0,
            timeout=timeout,
        )
    finally:
        if prev is None:
            os.environ.pop("GEMINI_MODELS", None)
        else:
            os.environ["GEMINI_MODELS"] = prev


def score_post_importance(
    *,
    headline: str,
    summary: str = "",
    source: str = "",
    text: str = "",
) -> dict[str, Any]:
    """Score an editorial post candidate 0–10.

    When ENFORCE_IMPORTANCE_GATE=false (default), computes a fast best-effort
    heuristic entity score without calling blocking LLM gates and always allows.
    """
    caps = get_cap_config()
    min_score = caps["min_importance_score"]
    combined = f"{headline}\n{summary}\n{text}".strip()
    entities = match_priority_entities(combined)

    if not caps["enforce_importance_gate"]:
        if entities["players"] and (entities["boards"] or entities["events"]):
            h_score = 9
        elif entities["players"] or entities["boards"] or entities["events"]:
            h_score = 8
        elif entities["has_tier1_entity"]:
            h_score = 7
        else:
            h_score = 5
        return {
            "score": h_score,
            "pass": True,
            "tier": "breaking" if h_score >= 9 else "uncapped_pass",
            "is_breaking_bonus": h_score >= 9,
            "min_gap_mins": 0,
            "matched_entities": entities,
            "reason": "importance_gate_disabled(heuristic_only)",
        }

    # Fast local reject for obvious low-value spam/filler with no news angle
    if entities["low_value_hits"]:
        return {
            "score": 2,
            "pass": False,
            "tier": "skip",
            "is_breaking_bonus": False,
            "min_gap_mins": caps["min_post_gap_mins"],
            "matched_entities": entities,
            "reason": f"low_value_pattern:{entities['low_value_hits'][0]}",
        }

    entity_summary = (
        f"players={entities['players'][:6]}, teams={entities['teams'][:6]}, "
        f"franchises={entities['franchises'][:5]}, boards={entities['boards'][:5]}, "
        f"events={entities['events'][:5]}"
    )

    system_prompt = (
        "You are the managing editor of @cricketcodes, a high-signal cricket Instagram page "
        "that publishes ONLY 2 major editorial posts per day. Return valid JSON ONLY."
    )
    user_prompt = f"""Score this candidate cricket news post from 0 to 10 on audience reach and importance.

SOURCE: {source}
HEADLINE: {headline}
BODY/SUMMARY: {summary or text[:1000]}
DETECTED TIER-1 ENTITIES: {entity_summary}

RUBRIC (BE STRICT):
- 9-10 (MAJOR BREAKING / bonus-eligible): Official ICC/BCCI/major board announcements, squad or captaincy news, retirements, serious Tier-1 player injuries, major tournament finals/world records, major IPL trade/retention/auction/franchise news.
- 7-8 (HIGH-VALUE / post-worthy): Clear match results, standout performances/stats, or verified quotes/news involving Tier-1 players, teams, or IPL franchises.
- 0-6 (SKIP): Minor domestic/U19 filler without Tier-1 impact, routine training/practice updates, off-field fluff, unverified rumors, generic clickbait questions, or low-interest duplicate angles.

Return JSON ONLY:
{{
  "importance_score": 0,
  "tier": "breaking|high_value|skip",
  "reason": "1 concise sentence explaining the score"
}}
"""
    try:
        res = _call_lite_gemini_json(system_prompt, user_prompt, timeout=20)
        raw_score = int(round(float(res.get("importance_score", 0))))
        score = max(0, min(10, raw_score))
        reason = str(res.get("reason") or "").strip()
    except Exception as exc:
        # FAIL CLOSED: never publish unverified filler on Gemini error/timeout
        return {
            "score": 0,
            "pass": False,
            "tier": "error_fail_closed",
            "is_breaking_bonus": False,
            "min_gap_mins": caps["min_post_gap_mins"],
            "matched_entities": entities,
            "reason": f"importance_gate_failed_closed:{redact_secrets(exc, max_len=120)}",
        }

    # Safety clamp: minor domestic stories with ZERO Tier-1 entities cannot sneak past 6
    if not entities["has_tier1_entity"] and score > 6:
        score = 6
        reason = f"No Tier-1 entity detected; capped at 6 ({reason})"

    is_breaking = score >= 9
    passed = score >= min_score
    tier = "breaking" if is_breaking else ("high_value" if passed else "skip")
    return {
        "score": score,
        "pass": passed,
        "tier": tier,
        "is_breaking_bonus": is_breaking,
        "min_gap_mins": caps["min_breaking_gap_mins"] if is_breaking else caps["min_post_gap_mins"],
        "matched_entities": entities,
        "reason": reason,
    }


def _infer_media_kind(entry: dict[str, Any]) -> str:
    mk = str(entry.get("media_kind") or "").strip().lower()
    if mk in {"post", "reel"}:
        return mk
    t = str(entry.get("type") or "").strip().lower()
    if "reel" in t or t == "video":
        return "reel"
    return "post"


def _parse_iso_utc(raw: Any) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def check_daily_publish_caps(
    media_kind: str,
    *,
    importance_score: int = 0,
    log_path: Path = PUBLISH_LOG_PATH,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Enforce rolling 24h daily caps and spacing timers using output/publish_log.jsonl.

    Distinguishes:
      - action='allow'       : safe to publish now
      - action='defer'       : ONLY a spacing timer (MIN_*_GAP_MINS) blocks publishing —
                               caller must NOT permanently mark the item seen!
      - action='cap_reached' : rolling 24h hard ceiling reached.
    """
    cfg = get_cap_config()
    kind = "reel" if media_kind == "reel" else "post"
    zero_counts = {"posts_24h": 0, "reels_24h": 0, "total_24h": 0}
    if not cfg["enforce_daily_caps"]:
        return {
            "allowed": True,
            "action": "allow",
            "reason": "caps_disabled(ENFORCE_DAILY_CAPS=false)",
            "counts": zero_counts,
            "wait_mins": 0.0,
        }

    now = now_utc or datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=24)
    is_breaking = kind == "post" and importance_score >= 9

    posts_24h = 0
    reels_24h = 0
    last_post_dt: datetime | None = None
    last_reel_dt: datetime | None = None
    last_any_dt: datetime | None = None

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
                dt = _parse_iso_utc(entry.get("timestamp"))
                if dt is None or dt < cutoff:
                    continue
                ek = _infer_media_kind(entry)
                if ek == "reel":
                    reels_24h += 1
                    if last_reel_dt is None or dt > last_reel_dt:
                        last_reel_dt = dt
                else:
                    posts_24h += 1
                    if last_post_dt is None or dt > last_post_dt:
                        last_post_dt = dt
                if last_any_dt is None or dt > last_any_dt:
                    last_any_dt = dt
        except Exception as exc:
            print(f"[caps] WARN: Failed to read {log_path.name}: {redact_secrets(exc, max_len=140)}", file=sys.stderr)

    total_24h = posts_24h + reels_24h
    counts = {"posts_24h": posts_24h, "reels_24h": reels_24h, "total_24h": total_24h}

    # 1. Rolling 24h caps (0 = unlimited; breaking bonus applies only when cap > 0 and score >= 9)
    max_total = (cfg["max_daily_total"] + (cfg["max_breaking_bonus"] if is_breaking else 0)) if cfg["max_daily_total"] > 0 else 0
    max_posts = (cfg["max_daily_posts"] + (cfg["max_breaking_bonus"] if is_breaking else 0)) if cfg["max_daily_posts"] > 0 else 0
    max_reels = cfg["max_daily_reels"] if cfg["max_daily_reels"] > 0 else 0

    if kind == "post" and max_posts > 0 and posts_24h >= max_posts:
        return {
            "allowed": False,
            "action": "cap_reached",
            "reason": f"daily_post_cap_reached({posts_24h}/{max_posts}, breaking={is_breaking})",
            "counts": counts,
            "wait_mins": 0.0,
        }
    if kind == "reel" and max_reels > 0 and reels_24h >= max_reels:
        return {
            "allowed": False,
            "action": "cap_reached",
            "reason": f"daily_reel_cap_reached({reels_24h}/{max_reels})",
            "counts": counts,
            "wait_mins": 0.0,
        }
    if max_total > 0 and total_24h >= max_total:
        return {
            "allowed": False,
            "action": "cap_reached",
            "reason": f"daily_total_cap_reached({total_24h}/{max_total}, breaking={is_breaking})",
            "counts": counts,
            "wait_mins": 0.0,
        }

    # 2. Spacing timers (0 = disabled; action='defer' so eligible items retry on a later tick)
    global_gap = cfg["min_breaking_gap_mins"] if is_breaking else cfg["min_global_gap_mins"]
    if global_gap > 0 and last_any_dt is not None:
        elapsed = (now - last_any_dt).total_seconds() / 60.0
        if elapsed < global_gap:
            wait_m = round(global_gap - elapsed, 1)
            return {
                "allowed": False,
                "action": "defer",
                "reason": f"global_gap_active({elapsed:.1f}m<{global_gap}m, wait={wait_m}m)",
                "counts": counts,
                "wait_mins": wait_m,
            }

    if kind == "post" and last_post_dt is not None:
        post_gap = cfg["min_breaking_gap_mins"] if is_breaking else cfg["min_post_gap_mins"]
        if post_gap > 0:
            elapsed = (now - last_post_dt).total_seconds() / 60.0
            if elapsed < post_gap:
                wait_m = round(post_gap - elapsed, 1)
                return {
                    "allowed": False,
                    "action": "defer",
                    "reason": f"post_gap_active({elapsed:.1f}m<{post_gap}m, wait={wait_m}m)",
                    "counts": counts,
                    "wait_mins": wait_m,
                }

    if kind == "reel" and cfg["min_reel_gap_mins"] > 0 and last_reel_dt is not None:
        reel_gap = cfg["min_reel_gap_mins"]
        elapsed = (now - last_reel_dt).total_seconds() / 60.0
        if elapsed < reel_gap:
            wait_m = round(reel_gap - elapsed, 1)
            return {
                "allowed": False,
                "action": "defer",
                "reason": f"reel_gap_active({elapsed:.1f}m<{reel_gap}m, wait={wait_m}m)",
                "counts": counts,
                "wait_mins": wait_m,
            }

    return {
        "allowed": True,
        "action": "allow",
        "reason": f"ok(posts={posts_24h}/{max_posts}, reels={reels_24h}/{max_reels}, total={total_24h}/{max_total})",
        "counts": counts,
        "wait_mins": 0.0,
    }
