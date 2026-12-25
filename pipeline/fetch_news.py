"""Fetch today's top cricket stories from ESPNcricinfo, Sky Sports Cricket, and BBC Cricket RSS feeds.

Groups stories covering the same event so every fact has at least 2 independent sources,
then saves structured clusters to output/news_clusters.json.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import re
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Iterable
from xml.etree import ElementTree as ET

import requests

ROOT_DIR = Path(__file__).resolve().parent.parent
OUTPUT_DIR = ROOT_DIR / "output"
DEFAULT_OUTPUT = OUTPUT_DIR / "news_clusters.json"

RSS_FEEDS: dict[str, list[str]] = {
    "ESPNcricinfo": [
        "https://www.espncricinfo.com/rss/content/story/feeds/0.xml",
    ],
    "Sky Sports Cricket": [
        "https://www.skysports.com/rss/12040",
        "https://www.wisden.com/feed",
    ],
    "BBC Cricket": [
        "https://feeds.bbci.co.uk/sport/cricket/rss.xml",
    ],
}

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (compatible; CricketIGStudio/1.0; "
        "+https://github.com/cricket-ig-studio)"
    ),
    "Accept": "application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
}

STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "been", "being", "but", "by",
    "can", "could", "day", "did", "do", "does", "for", "from", "had", "has",
    "have", "he", "her", "his", "how", "in", "into", "is", "it", "its", "just",
    "like", "may", "more", "most", "new", "not", "now", "of", "on", "one", "or",
    "out", "over", "says", "said", "set", "she", "so", "than", "that", "the",
    "their", "them", "they", "this", "to", "two", "up", "was", "we", "were",
    "what", "when", "who", "will", "with", "would", "year", "years", "cricket",
    "match", "matches", "series", "tour", "news", "live", "update", "updates",
    "after", "before", "against", "first", "second", "third", "final", "win",
    "wins", "won", "beat", "beats", "lose", "loses", "lost", "report",
}

TAG_RE = re.compile(r"<[^>]+>")
TOKEN_RE = re.compile(r"[a-z0-9]+")
ENTITY_RE = re.compile(r"\b[A-Z][a-zA-Z]{2,}(?:\s+[A-Z][a-zA-Z]{2,})?\b")


@dataclass
class Story:
    source: str
    title: str
    url: str
    summary: str
    published_at: str
    tokens: list[str] = field(default_factory=list)
    entities: list[str] = field(default_factory=list)

    def to_public_dict(self) -> dict:
        return {
            "source": self.source,
            "title": self.title,
            "url": self.url,
            "summary": self.summary,
            "published_at": self.published_at,
        }


def strip_html(text: str | None) -> str:
    if not text:
        return ""
    cleaned = TAG_RE.sub(" ", html.unescape(text))
    return re.sub(r"\s+", " ", cleaned).strip()


def tokenize(text: str) -> list[str]:
    words = [w for w in TOKEN_RE.findall(text.lower()) if len(w) > 2 and w not in STOPWORDS]
    return sorted(set(words))


def extract_entities(text: str) -> list[str]:
    ignored = {
        "The", "This", "That", "With", "From", "After", "Before", "Watch",
        "Video", "Live", "Cricket", "Sport", "BBC", "ICC", "ESPN", "ESPNcricinfo",
        "Breaking", "Report", "Analysis", "Today", "Tomorrow", "Yesterday",
    }
    found = {
        match.strip().lower()
        for match in ENTITY_RE.findall(text)
        if match.strip() not in ignored
    }
    return sorted(found)


def parse_date(raw: str | None) -> datetime:
    if not raw:
        return datetime.now(timezone.utc)
    raw = raw.strip()
    try:
        dt = parsedate_to_datetime(raw)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        pass
    try:
        iso = raw.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return datetime.now(timezone.utc)


def _local_name(tag: str) -> str:
    return tag.split("}", 1)[-1].lower() if "}" in tag else tag.lower()


def _child_text(elem: ET.Element, *names: str) -> str:
    targets = {n.lower() for n in names}
    for child in elem:
        if _local_name(child.tag) in targets:
            if child.text and child.text.strip():
                return child.text.strip()
            href = child.attrib.get("href")
            if href:
                return href.strip()
    return ""


def parse_feed_xml(xml_bytes: bytes, source: str) -> list[Story]:
    stories: list[Story] = []
    root = ET.fromstring(xml_bytes)

    items = [el for el in root.iter() if _local_name(el.tag) in {"item", "entry"}]
    for item in items:
        title = strip_html(_child_text(item, "title"))
        url = _child_text(item, "link", "id").strip()
        summary = strip_html(_child_text(item, "description", "summary", "content"))
        pub_raw = _child_text(item, "pubDate", "published", "updated", "date")

        if not title or not url.startswith("http"):
            continue

        published_dt = parse_date(pub_raw)
        combined = f"{title} {summary[:280]}"
        stories.append(
            Story(
                source=source,
                title=title,
                url=url,
                summary=summary[:500],
                published_at=published_dt.astimezone(timezone.utc).isoformat(),
                tokens=tokenize(combined),
                entities=extract_entities(title),
            )
        )
    return stories


def fetch_source(source: str, urls: Iterable[str], timeout: int = 12) -> tuple[list[Story], list[str]]:
    errors: list[str] = []
    for url in urls:
        try:
            resp = requests.get(url, headers=HEADERS, timeout=timeout)
            resp.raise_for_status()
            stories = parse_feed_xml(resp.content, source)
            if stories:
                return stories, errors
            errors.append(f"{source}: feed returned 0 items ({url})")
        except Exception as exc:
            errors.append(f"{source}: failed {url} -> {exc}")
    return [], errors


def similarity(a: Story, b: Story) -> float:
    ta, tb = set(a.tokens), set(b.tokens)
    if not ta or not tb:
        return 0.0
    jaccard = len(ta & tb) / len(ta | tb)

    ea, eb = set(a.entities), set(b.entities)
    entity_score = 0.0
    if ea and eb:
        entity_overlap = len(ea & eb)
        entity_score = entity_overlap / min(len(ea), len(eb))

    # Boost when headlines share >= 2 strong content tokens directly
    title_a = set(tokenize(a.title))
    title_b = set(tokenize(b.title))
    title_overlap = len(title_a & title_b)
    title_bonus = 0.14 if title_overlap >= 3 else (0.07 if title_overlap == 2 else 0.0)

    return min(1.0, (0.55 * jaccard) + (0.35 * entity_score) + title_bonus)


def cluster_stories(stories: list[Story], threshold: float = 0.28) -> list[dict]:
    clusters: list[list[Story]] = []

    for story in stories:
        best_idx = -1
        best_score = 0.0
        for idx, cluster in enumerate(clusters):
            # Compare against all stories in cluster; keep strongest match
            score = max(similarity(story, member) for member in cluster)
            if score > best_score:
                best_score = score
                best_idx = idx
        if best_idx >= 0 and best_score >= threshold:
            clusters[best_idx].append(story)
        else:
            clusters.append([story])

    formatted: list[dict] = []
    for cluster in clusters:
        unique_sources = sorted({s.source for s in cluster})
        # Deduplicate exact URLs while preserving order
        seen_urls: set[str] = set()
        deduped_stories: list[Story] = []
        for s in cluster:
            if s.url not in seen_urls:
                seen_urls.add(s.url)
                deduped_stories.append(s)

        lead = deduped_stories[0]
        shared_terms = sorted(
            set.intersection(*(set(s.tokens) for s in deduped_stories))
        ) if len(deduped_stories) > 1 else lead.tokens[:6]

        cid_seed = "|".join(sorted(s.url for s in deduped_stories))
        cluster_id = hashlib.sha1(cid_seed.encode("utf-8")).hexdigest()[:10]

        verified_urls: list[str] = []
        used_sources: set[str] = set()
        for s in deduped_stories:
            if s.source not in used_sources:
                verified_urls.append(s.url)
                used_sources.add(s.source)

        formatted.append(
            {
                "cluster_id": cluster_id,
                "headline": lead.title,
                "source_count": len(unique_sources),
                "sources": unique_sources,
                "verified": len(unique_sources) >= 2,
                "verified_urls": verified_urls,
                "shared_keywords": shared_terms[:10],
                "latest_published_at": max(s.published_at for s in deduped_stories),
                "stories": [s.to_public_dict() for s in deduped_stories],
            }
        )

    formatted.sort(
        key=lambda c: (c["verified"], c["source_count"], len(c["stories"]), c["latest_published_at"]),
        reverse=True,
    )
    return formatted


def build_mock_stories() -> list[Story]:
    now = datetime.now(timezone.utc).isoformat()
    raw = [
        (
            "ESPNcricinfo",
            "Bumrah takes five-wicket haul as India crush Australia in Boxing Day Test thriller",
            "https://www.espncricinfo.com/story/bumrah-five-for-india-australia-boxing-day-test",
            "Jasprit Bumrah produced a spell of 5/42 to bowl Australia out for 198, giving India a commanding 146-run lead on day three.",
        ),
        (
            "BBC Cricket",
            "Jasprit Bumrah five-for puts India in command against Australia in Boxing Day Test",
            "https://www.bbc.com/sport/cricket/articles/india-australia-bumrah-boxing-day-test",
            "India paceman Jasprit Bumrah claimed 5-42 as Australia collapsed to 198 all out, leaving the visitors ahead by 146 runs.",
        ),
        (
            "ICC",
            "Bumrah moves to top of ICC Test bowling rankings after 5/42 against Australia",
            "https://www.icc-cricket.com/news/bumrah-tops-test-rankings-india-australia",
            "Following his 5/42 against Australia in Melbourne, Jasprit Bumrah strengthened his hold at No. 1 with 907 rating points.",
        ),
        (
            "ESPNcricinfo",
            "England name unchanged XI for white-ball opener against South Africa",
            "https://www.espncricinfo.com/story/england-unchanged-xi-south-africa-white-ball",
            "England have retained the same bowling attack for Friday's opening ODI against South Africa.",
        ),
        (
            "BBC Cricket",
            "England stick with unchanged XI ahead of South Africa ODI opener",
            "https://www.bbc.com/sport/cricket/articles/england-south-africa-unchanged-xi",
            "Captain confirms England will field an unchanged lineup in the first ODI against South Africa.",
        ),
    ]
    return [
        Story(
            source=src,
            title=title,
            url=url,
            summary=summary,
            published_at=now,
            tokens=tokenize(f"{title} {summary}"),
            entities=extract_entities(title),
        )
        for src, title, url, summary in raw
    ]


def filter_recent(stories: list[Story], hours: int) -> list[Story]:
    if hours <= 0:
        return stories
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    return [s for s in stories if parse_date(s.published_at) >= cutoff]


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch and cluster cricket RSS news.")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT, help="Output JSON path.")
    parser.add_argument("--hours", type=int, default=36, help="Keep stories within the last N hours.")
    parser.add_argument("--threshold", type=float, default=0.28, help="Cluster similarity threshold.")
    parser.add_argument("--mock", action="store_true", help="Use bundled sample stories (offline mode).")
    args = parser.parse_args()

    all_stories: list[Story] = []
    errors: list[str] = []

    if args.mock:
        all_stories = build_mock_stories()
    else:
        for source, urls in RSS_FEEDS.items():
            stories, source_errors = fetch_source(source, urls)
            all_stories.extend(stories)
            errors.extend(source_errors)
            print(f"[fetch_news] {source}: fetched {len(stories)} stories")

    if not all_stories:
        print("[fetch_news] ERROR: No stories fetched from any feed.", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    recent_stories = filter_recent(all_stories, args.hours)
    used_window = f"last_{args.hours}h"
    if len(recent_stories) < 4:
        recent_stories = all_stories
        used_window = "all_available_fallback"

    clusters = cluster_stories(recent_stories, threshold=args.threshold)
    verified_clusters = [c for c in clusters if c["verified"]]

    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "mode": "mock" if args.mock else "live_rss",
        "window": used_window,
        "feeds": list(RSS_FEEDS.keys()),
        "total_stories_fetched": len(all_stories),
        "total_stories_clustered": len(recent_stories),
        "verified_cluster_count": len(verified_clusters),
        "errors": errors,
        "verified_clusters": verified_clusters,
        "all_clusters": clusters,
    }

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")

    print(
        f"[fetch_news] Saved {len(verified_clusters)} verified (>=2 sources) / "
        f"{len(clusters)} total clusters -> {args.output}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
