"""Direct Cloudinary + Instagram Graph API auto-publisher for @cricketcodes.

Features:
  - Uses Authorization: Bearer <IG_ACCESS_TOKEN> in HTTP headers (never in URL query strings).
  - Detects login type (graph.facebook.com = Facebook Login vs graph.instagram.com = Instagram Login)
    and gates Facebook-Login-only caption add-ons strictly behind is_facebook_login + ENABLE_CAPTION_ADDONS.
  - Caption sanitization: caps at 2,200 chars, deduplicates hashtags case-insensitively, removes
    broken punctuation/hyphens inside tags, and hard-caps hashtags at 5 max.
  - Image posts: alt_text (<=1000 chars), digits-only location_id, optional poll_options (2-4, <=25 chars,
                 JSON <=200 chars) OR use_comment_prompt=True (never both). Logs caption_add_on_attachment_status.
  - Reels: share_to_feed=true, optional cover_image_path (1080x1920 sRGB JPEG <=8MB, cleaned up alongside
           video), safe thumb_offset=2000 fallback (clamped to video duration), audio_name (<=60 chars),
           location_id, optional poll_options (FB Login only), optional TRIAL_REELS=false env flag.
  - Dynamic 24h quota check, safe Reel polling, idempotent publish retry, and guaranteed finally: cleanup.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import requests
from dotenv import load_dotenv
from PIL import Image, ImageCms

ROOT_DIR = Path(__file__).resolve().parent.parent
OUTPUT_DIR = ROOT_DIR / "output"
LOCATION_IDS_PATH = ROOT_DIR / "config" / "location_ids.json"
CLOUDINARY_FOLDER = "cricketcodes_tmp"

IMAGE_EXTS = {".png", ".jpg", ".jpeg"}
VIDEO_EXTS = {".mp4"}

MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_VIDEO_BYTES = 100 * 1024 * 1024  # Cloudinary Free plan upload cap
MIN_IMAGE_WIDTH = 320
MAX_IMAGE_WIDTH = 1440
MIN_ASPECT = 4.0 / 5.0  # 0.80
MAX_ASPECT = 1.91

MAX_CAPTION_CHARS = 2200
MAX_HASHTAGS = 5
MAX_ALT_TEXT_CHARS = 250
MAX_AUDIO_NAME_CHARS = 60
MAX_POLL_JSON_CHARS = 200
DEFAULT_THUMB_OFFSET_MS = 2000
MAX_REEL_DURATION_MS = 180_000  # Instagram non-recommendation cutoff (180s)

REEL_POLL_INTERVAL_SECONDS = 30
REEL_POLL_MAX_SECONDS = 300  # 5 minutes
DEFAULT_PROFILE_URL = "https://www.instagram.com/cricketcodes/"

load_dotenv(ROOT_DIR / ".env")

try:
    from pipeline.security import redact_secrets
except ImportError:
    from security import redact_secrets

HASHTAG_TOKEN_RE = re.compile(r"#[^\s#]+")


def get_api_config() -> tuple[str, str, str]:
    version = (os.getenv("IG_API_VERSION") or "v27.0").strip() or "v27.0"
    ig_user_id = (os.getenv("IG_USER_ID") or "").strip()
    token = (os.getenv("IG_ACCESS_TOKEN") or "").strip()
    if not token:
        raise RuntimeError("IG_ACCESS_TOKEN is not set in .env")
    host = (os.getenv("IG_GRAPH_HOST") or "graph.facebook.com").strip().lower() or "graph.facebook.com"
    base_url = f"https://{host}/{version}"
    return base_url, ig_user_id, token


def get_login_info() -> tuple[str, bool, bool]:
    """Return (host, is_facebook_login, enable_caption_addons)."""
    host = (os.getenv("IG_GRAPH_HOST") or "graph.facebook.com").strip().lower() or "graph.facebook.com"
    is_fb = "graph.facebook.com" in host
    raw_flag = os.getenv("ENABLE_CAPTION_ADDONS")
    if raw_flag is None or not raw_flag.strip():
        enable_addons = is_fb
    else:
        enable_addons = is_fb and raw_flag.strip().lower() in {"1", "true", "yes", "on"}
    return host, is_fb, enable_addons


def auth_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# ---------------------------------------------------------------------------
# Caption & Metadata Sanitizers
# ---------------------------------------------------------------------------

def sanitize_caption(caption: str, max_hashtags: int = MAX_HASHTAGS, max_chars: int = MAX_CAPTION_CHARS) -> str:
    """Clean hashtags (alphanumeric+underscore only, dedup case-insensitively, cap at 5)
    and cap total caption length at 2,200 chars.
    """
    seen_tags: set[str] = set()
    kept_count = 0

    def _replace_tag(match: re.Match[str]) -> str:
        nonlocal kept_count
        raw = match.group(0)[1:]  # strip leading #
        cleaned = re.sub(r"[^A-Za-z0-9_]", "", raw)
        if not cleaned or cleaned.isdigit():
            return ""
        lower = cleaned.lower()
        if lower in seen_tags or kept_count >= max_hashtags:
            return ""
        seen_tags.add(lower)
        kept_count += 1
        return f"#{cleaned}"

    text = HASHTAG_TOKEN_RE.sub(_replace_tag, caption or "")
    # Clean up excess spaces left by stripped hashtags on each line while preserving blank lines
    cleaned_lines: list[str] = []
    for line in text.splitlines():
        line_clean = re.sub(r"[ \t]{2,}", " ", line).strip()
        cleaned_lines.append(line_clean)
    # Collapse 3+ consecutive blank lines to 1 blank line
    joined = re.sub(r"\n{3,}", "\n\n", "\n".join(cleaned_lines)).strip()
    if len(joined) > max_chars:
        joined = joined[: max_chars - 1].rstrip() + "…"
    return joined


def sanitize_alt_text(alt_text: str | None) -> str | None:
    if not alt_text:
        return None
    # Strip hashtags & collapse whitespace
    cleaned = re.sub(r"#\S+", "", str(alt_text))
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned:
        return None
    return cleaned[:MAX_ALT_TEXT_CHARS]


def sanitize_audio_name(audio_name: str | None) -> str | None:
    if not audio_name:
        return None
    cleaned = re.sub(r"[\r\n\t]+", " ", str(audio_name)).strip()
    cleaned = re.sub(r"\s{2,}", " ", cleaned)
    return cleaned[:MAX_AUDIO_NAME_CHARS] if cleaned else None


def sanitize_location_id(location_id: str | None) -> str | None:
    if not location_id:
        return None
    val = str(location_id).strip()
    return val if val.isdigit() else None


def lookup_location_id(venue_hint: str | None) -> str | None:
    if not venue_hint or not LOCATION_IDS_PATH.exists():
        return None
    try:
        data = json.loads(LOCATION_IDS_PATH.read_text(encoding="utf-8"))
        needle = venue_hint.strip().lower()
        for k, v in data.items():
            if k.startswith("_") or not isinstance(v, (str, int)):
                continue
            if k.strip().lower() == needle or needle in k.strip().lower():
                return sanitize_location_id(str(v))
    except Exception:
        return None
    return None


POLL_KEYS = ("option_a", "option_b", "option_c", "option_d")


def build_poll_attachment(poll_options: list[str] | None) -> str | None:
    """Build Meta's exact poll_attachment JSON schema:
    {"option_a":"...","option_b":"..."} (plus optional option_c, option_d).
    Strict validation: 2-4 options, 1-25 chars each, serialized JSON <= 200 chars.
    """
    if not poll_options or not isinstance(poll_options, list):
        return None
    if len(poll_options) < 2 or len(poll_options) > 4:
        return None

    cleaned: list[str] = []
    seen: set[str] = set()
    for opt in poll_options:
        txt = re.sub(r"\s+", " ", str(opt or "")).strip()
        if not txt or len(txt) > 25:
            return None
        if txt.lower() in seen:
            return None
        seen.add(txt.lower())
        cleaned.append(txt)

    if len(cleaned) < 2:
        return None

    obj = {POLL_KEYS[idx]: val for idx, val in enumerate(cleaned)}
    payload = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    if len(payload) > MAX_POLL_JSON_CHARS:
        return None
    return payload


def _log_config_issue(payload: Any, context: str) -> None:
    if isinstance(payload, dict) and payload.get("config_issue"):
        print(
            f"[publish_ig] WARN: Meta returned config_issue during {context}: "
            f"{json.dumps(payload['config_issue'], ensure_ascii=False)}",
            file=sys.stderr,
            flush=True,
        )


def _check_graph_response(resp: requests.Response, context: str) -> dict[str, Any]:
    try:
        data = resp.json()
    except Exception:
        data = {"raw": redact_secrets(resp.text, max_len=180)}

    _log_config_issue(data, context)

    if not resp.ok:
        raise RuntimeError(
            redact_secrets(
                f"Instagram Graph API {context} failed (HTTP {resp.status_code}): "
                f"{json.dumps(data, ensure_ascii=False)}",
                max_len=280,
            )
        )
    if isinstance(data, dict) and data.get("error"):
        raise RuntimeError(
            redact_secrets(
                f"Instagram Graph API {context} returned error: "
                f"{json.dumps(data['error'], ensure_ascii=False)}",
                max_len=280,
            )
        )
    return data if isinstance(data, dict) else {"data": data}


def find_bin(name: str) -> str:
    found = shutil.which(name)
    if found:
        return found
    local_app = os.environ.get("LOCALAPPDATA", "")
    if local_app:
        winget_root = Path(local_app) / "Microsoft" / "WinGet" / "Packages"
        matches = list(winget_root.glob(f"Gyan.FFmpeg*/ffmpeg-*/bin/{name}.exe"))
        if matches:
            return str(matches[0])
    raise RuntimeError(
        f"{name} not found on PATH or in WinGet packages. Install via: winget install --id Gyan.FFmpeg -e"
    )


def find_ffmpeg() -> str:
    return find_bin("ffmpeg")


def probe_video_duration_ms(video_path: Path) -> int | None:
    try:
        ffprobe_bin = find_bin("ffprobe")
        res = subprocess.run(
            [
                ffprobe_bin, "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                str(video_path),
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if res.returncode == 0 and res.stdout.strip():
            return int(float(res.stdout.strip()) * 1000)
    except Exception:
        return None
    return None


def cmd_whoami() -> int:
    base_url, ig_user_id, token = get_api_config()
    host, is_fb, enable_addons = get_login_info()
    print(
        f"[publish_ig] Login mode: {'Facebook Login' if is_fb else 'Instagram Login'} "
        f"({host}) | ENABLE_CAPTION_ADDONS={enable_addons}"
    )
    headers = auth_headers(token)

    if ig_user_id:
        url = f"{base_url}/{ig_user_id}"
        resp = requests.get(url, headers=headers, params={"fields": "id,username"}, timeout=30)
        data = _check_graph_response(resp, "whoami (direct IG_USER_ID)")
        print(
            f"[publish_ig] Authenticated IG Account: "
            f"id={data.get('id')} username=@{data.get('username')} (API {base_url.rsplit('/', 1)[-1]})"
        )
        return 0

    url = f"{base_url}/me/assigned_instagram_accounts"
    resp = requests.get(url, headers=headers, params={"fields": "id,username"}, timeout=30)
    data = _check_graph_response(resp, "whoami (/me/assigned_instagram_accounts fallback)")
    accounts = data.get("data") or []
    if not accounts:
        print(
            "[publish_ig] WARN: /me/assigned_instagram_accounts returned an empty list. "
            "Set IG_USER_ID in .env for Unified Login system-user tokens.",
            file=sys.stderr,
        )
        return 1
    for acc in accounts:
        print(f"[publish_ig] Assigned IG Account: id={acc.get('id')} username=@{acc.get('username')}")
    return 0


def get_quota_status() -> tuple[int, int]:
    base_url, ig_user_id, token = get_api_config()
    if not ig_user_id:
        raise RuntimeError("IG_USER_ID is not set in .env")
    url = f"{base_url}/{ig_user_id}/content_publishing_limit"
    resp = requests.get(
        url,
        headers=auth_headers(token),
        params={"fields": "quota_usage,config"},
        timeout=30,
    )
    data = _check_graph_response(resp, "content_publishing_limit")
    entry = data["data"][0] if isinstance(data.get("data"), list) and data["data"] else data
    quota_usage = int(entry.get("quota_usage") or 0)
    quota_total = int((entry.get("config") or {}).get("quota_total") or 100)
    return quota_usage, quota_total


def check_publishing_quota(base_url: str, ig_user_id: str, token: str) -> tuple[int, int]:
    url = f"{base_url}/{ig_user_id}/content_publishing_limit"
    resp = requests.get(
        url,
        headers=auth_headers(token),
        params={"fields": "quota_usage,config"},
        timeout=30,
    )
    data = _check_graph_response(resp, "content_publishing_limit")
    entry = data["data"][0] if isinstance(data.get("data"), list) and data["data"] else data

    quota_usage = int(entry.get("quota_usage") or 0)
    config = entry.get("config") or {}
    quota_total_raw = config.get("quota_total")
    if quota_total_raw is None:
        raise RuntimeError(
            f"Meta content_publishing_limit response missing config.quota_total: {json.dumps(data)}"
        )
    quota_total = int(quota_total_raw)
    print(f"[publish_ig] Publishing quota (rolling 24h): {quota_usage}/{quota_total} used")
    if quota_usage >= quota_total:
        raise RuntimeError(
            f"Rolling 24-hour publishing quota reached ({quota_usage}/{quota_total}). Aborting cleanly."
        )
    return quota_usage, quota_total


def _is_srgb_jpeg(path: Path, img: Image.Image) -> bool:
    if path.suffix.lower() not in {".jpg", ".jpeg"} or img.format != "JPEG" or img.mode != "RGB":
        return False
    icc_bytes = img.info.get("icc_profile")
    if not icc_bytes:
        return True
    try:
        profile = ImageCms.ImageCmsProfile(io.BytesIO(icc_bytes))
        desc = ImageCms.getProfileDescription(profile) or ""
        return "srgb" in desc.lower()
    except Exception:
        return False


def prepare_image(input_path: Path, *, enforce_reel_cover: bool = False) -> tuple[Path, Path | None]:
    """Ensure image meets Meta JPEG/sRGB/size specs."""
    srgb_profile = ImageCms.createProfile("sRGB")
    srgb_bytes = ImageCms.ImageCmsProfile(srgb_profile).tobytes()

    with Image.open(input_path) as raw_img:
        width, height = raw_img.size
        aspect = width / max(1, height)
        if not enforce_reel_cover and (aspect < (MIN_ASPECT - 1e-3) or aspect > (MAX_ASPECT + 1e-3)):
            raise RuntimeError(
                f"Image aspect ratio {aspect:.3f} ({width}x{height}) is outside Meta's "
                f"allowed range [{MIN_ASPECT:.2f}, {MAX_ASPECT:.2f}]."
            )

        already_ok = (
            _is_srgb_jpeg(input_path, raw_img)
            and (True if enforce_reel_cover else MIN_IMAGE_WIDTH <= width <= MAX_IMAGE_WIDTH)
            and input_path.stat().st_size <= MAX_IMAGE_BYTES
        )
        if already_ok:
            label = "Cover" if enforce_reel_cover else "Image"
            print(
                f"[publish_ig] {label} pre-flight OK: {input_path.name} "
                f"({width}x{height}, aspect={aspect:.2f}, {input_path.stat().st_size / 1024:.0f} KB, sRGB JPEG)"
            )
            return input_path, None

        icc_bytes = raw_img.info.get("icc_profile")
        if icc_bytes:
            try:
                src_profile = ImageCms.ImageCmsProfile(io.BytesIO(icc_bytes))
                base_img = raw_img.convert("RGB") if raw_img.mode not in ("RGB", "L") else raw_img
                converted = ImageCms.profileToProfile(base_img, src_profile, srgb_profile, outputMode="RGB")
            except Exception:
                converted = raw_img.convert("RGB")
        elif raw_img.mode in ("RGBA", "LA", "P"):
            rgba = raw_img.convert("RGBA")
            bg = Image.new("RGB", rgba.size, (10, 15, 30))
            bg.paste(rgba, mask=rgba.split()[-1])
            converted = bg
        else:
            converted = raw_img.convert("RGB")

        if enforce_reel_cover:
            if converted.size != (1080, 1920):
                converted = converted.resize((1080, 1920), Image.Resampling.LANCZOS)
        elif converted.width > MAX_IMAGE_WIDTH:
            new_h = round(converted.height * (MAX_IMAGE_WIDTH / converted.width))
            converted = converted.resize((MAX_IMAGE_WIDTH, new_h), Image.Resampling.LANCZOS)
        elif converted.width < MIN_IMAGE_WIDTH:
            new_h = round(converted.height * (MIN_IMAGE_WIDTH / converted.width))
            converted = converted.resize((MIN_IMAGE_WIDTH, new_h), Image.Resampling.LANCZOS)

        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        temp_jpg = OUTPUT_DIR / f"_tmp_publish_{input_path.stem}.jpg"
        saved_quality = 95
        for quality in (95, 92, 88, 84, 78, 72):
            converted.save(
                temp_jpg, format="JPEG", quality=quality, optimize=True, icc_profile=srgb_bytes
            )
            saved_quality = quality
            if temp_jpg.stat().st_size <= MAX_IMAGE_BYTES:
                break

        size_bytes = temp_jpg.stat().st_size
        if size_bytes > MAX_IMAGE_BYTES:
            temp_jpg.unlink(missing_ok=True)
            raise RuntimeError(f"Converted JPEG exceeds 8 MB ({size_bytes / (1024 * 1024):.2f} MB).")

        out_w, out_h = converted.size
        print(
            f"[publish_ig] {'Cover' if enforce_reel_cover else 'Image'} pre-flight converted: "
            f"{input_path.name} -> {temp_jpg.name} ({out_w}x{out_h}, q={saved_quality}, "
            f"{size_bytes / 1024:.0f} KB, sRGB JPEG)"
        )
        return temp_jpg, temp_jpg


def prepare_reel(input_path: Path) -> tuple[Path, Path]:
    size_bytes = input_path.stat().st_size
    if size_bytes > MAX_VIDEO_BYTES:
        raise RuntimeError(
            f"Reel exceeds 100 MB Cloudinary Free plan limit ({size_bytes / (1024 * 1024):.2f} MB)."
        )

    ffmpeg_bin = find_ffmpeg()
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    temp_mp4 = OUTPUT_DIR / f"_tmp_publish_{input_path.stem}_faststart.mp4"
    cmd = [
        ffmpeg_bin, "-y", "-i", str(input_path),
        "-c", "copy", "-movflags", "+faststart", str(temp_mp4),
    ]
    print(f"[publish_ig] Reel pre-flight: remuxing with +faststart -> {temp_mp4.name}")
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0 or not temp_mp4.exists():
        temp_mp4.unlink(missing_ok=True)
        raise RuntimeError(f"FFmpeg faststart remux failed: {res.stderr[-500:]}")

    print(
        f"[publish_ig] Reel pre-flight OK: {temp_mp4.name} "
        f"({temp_mp4.stat().st_size / (1024 * 1024):.2f} MB, faststart moov atom ready)"
    )
    return temp_mp4, temp_mp4


def configure_cloudinary():
    import cloudinary
    import cloudinary.uploader

    cloud_name = (os.getenv("CLOUDINARY_CLOUD_NAME") or "").strip()
    api_key = (os.getenv("CLOUDINARY_API_KEY") or "").strip()
    api_secret = (os.getenv("CLOUDINARY_API_SECRET") or "").strip()
    if not (cloud_name and api_key and api_secret):
        raise RuntimeError(
            "Cloudinary credentials missing (CLOUDINARY_CLOUD_NAME, CLOUDINARY_API_KEY, CLOUDINARY_API_SECRET)."
        )
    cloudinary.config(cloud_name=cloud_name, api_key=api_key, api_secret=api_secret, secure=True)
    return cloudinary.uploader


def _check_container_status(base_url: str, container_id: str, token: str) -> tuple[str, dict[str, Any]]:
    url = f"{base_url}/{container_id}"
    resp = requests.get(
        url,
        headers=auth_headers(token),
        params={"fields": "status_code,status"},
        timeout=30,
    )
    data = _check_graph_response(resp, f"container status ({container_id})")
    return str(data.get("status_code") or "").upper(), data


def wait_for_reel_container(base_url: str, container_id: str, token: str) -> None:
    deadline = time.monotonic() + REEL_POLL_MAX_SECONDS
    attempt = 0
    while True:
        attempt += 1
        status_code, data = _check_container_status(base_url, container_id, token)
        print(
            f"[publish_ig] Poll #{attempt} container {container_id}: "
            f"status_code={status_code} status={data.get('status', '')}",
            flush=True,
        )
        if status_code == "FINISHED":
            return
        if status_code in {"ERROR", "EXPIRED"}:
            raise RuntimeError(
                f"Reel container {container_id} failed with {status_code}: {json.dumps(data, ensure_ascii=False)}"
            )
        if time.monotonic() + REEL_POLL_INTERVAL_SECONDS > deadline:
            raise RuntimeError(
                f"Timed out waiting for Reel container {container_id} to reach FINISHED "
                f"(last status_code={status_code})."
            )
        time.sleep(REEL_POLL_INTERVAL_SECONDS)


def _log_addon_status(data: dict[str, Any]) -> None:
    addon_status = data.get("caption_add_on_attachment_status")
    if addon_status:
        print(
            f"[publish_ig] WARN: caption_add_on_attachment_status={addon_status} "
            "(post itself published OK).",
            file=sys.stderr,
            flush=True,
        )


def publish_container_idempotent(
    base_url: str,
    ig_user_id: str,
    container_id: str,
    token: str,
) -> str:
    url = f"{base_url}/{ig_user_id}/media_publish"
    headers = auth_headers(token)
    payload = {"creation_id": container_id}

    for attempt in (1, 2):
        try:
            resp = requests.post(url, headers=headers, data=payload, timeout=60)
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
            print(
                f"[publish_ig] WARN: media_publish attempt {attempt} hit {type(exc).__name__}; "
                "checking container status before retrying...",
                file=sys.stderr,
                flush=True,
            )
            status_code, data = _check_container_status(base_url, container_id, token)
            if status_code == "PUBLISHED":
                print(f"[publish_ig] Container {container_id} is already PUBLISHED (not retrying).", flush=True)
                return str(data.get("id") or container_id)
            if attempt == 2:
                raise
            continue

        if resp.status_code >= 500:
            print(
                f"[publish_ig] WARN: media_publish attempt {attempt} returned HTTP {resp.status_code}; "
                "checking container status before retrying...",
                file=sys.stderr,
                flush=True,
            )
            _log_config_issue(resp.text, "media_publish")
            status_code, data = _check_container_status(base_url, container_id, token)
            if status_code == "PUBLISHED":
                print(f"[publish_ig] Container {container_id} is already PUBLISHED (not retrying).", flush=True)
                return str(data.get("id") or container_id)
            if attempt == 2:
                _check_graph_response(resp, "media_publish")
            continue

        data = _check_graph_response(resp, "media_publish")
        _log_addon_status(data)
        media_id = str(data.get("id") or "")
        print(f"[publish_ig] PUBLISHED media_id={media_id}")
        return media_id

    raise RuntimeError(f"Failed to publish container {container_id}")


def fetch_media_permalink(base_url: str, media_id: str, token: str) -> str:
    """Fetch exact live Instagram permalink for a published media_id.

    Falls back gracefully to https://www.instagram.com/cricketcodes/ on any error
    so a permalink lookup hiccup never breaks publishing.
    """
    if not media_id:
        return DEFAULT_PROFILE_URL
    try:
        resp = requests.get(
            f"{base_url}/{media_id}",
            headers=auth_headers(token),
            params={"fields": "permalink"},
            timeout=20,
        )
        data = _check_graph_response(resp, "fetch media permalink")
        link = str(data.get("permalink") or "").strip()
        if link.startswith(("http://", "https://")):
            return link
    except Exception as exc:
        safe_err = redact_secrets(exc, max_len=180)
        if token and token in safe_err:
            safe_err = safe_err.replace(token, "[REDACTED]")
        print(
            f"[publish_ig] WARN: Permalink lookup failed for {media_id} "
            f"({safe_err}); falling back to {DEFAULT_PROFILE_URL}",
            file=sys.stderr,
        )
    return DEFAULT_PROFILE_URL


def publish_image(
    media_path: Path,
    caption: str,
    *,
    alt_text: str | None = None,
    location_id: str | None = None,
    poll_options: list[str] | None = None,
    use_comment_prompt: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    return publish_media(
        media_path,
        caption,
        alt_text=alt_text,
        location_id=location_id,
        poll_options=poll_options,
        use_comment_prompt=use_comment_prompt,
        dry_run=dry_run,
    )


def publish_reel(
    media_path: Path,
    caption: str,
    *,
    cover_image_path: Path | None = None,
    audio_name: str | None = None,
    location_id: str | None = None,
    poll_options: list[str] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    return publish_media(
        media_path,
        caption,
        cover_image_path=cover_image_path,
        audio_name=audio_name,
        location_id=location_id,
        poll_options=poll_options,
        dry_run=dry_run,
    )


def publish_media(
    media_path: Path,
    caption: str,
    *,
    alt_text: str | None = None,
    location_id: str | None = None,
    poll_options: list[str] | None = None,
    use_comment_prompt: bool = False,
    cover_image_path: Path | None = None,
    audio_name: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    if not media_path.exists():
        raise FileNotFoundError(f"Media file not found: {media_path}")

    ext = media_path.suffix.lower()
    if ext in IMAGE_EXTS:
        media_kind = "image"
        resource_type = "image"
    elif ext in VIDEO_EXTS:
        media_kind = "reel"
        resource_type = "video"
    else:
        raise ValueError(f"Unsupported media extension '{ext}'. Allowed: .png, .jpg, .jpeg, .mp4")

    base_url, ig_user_id, token = get_api_config()
    host, is_fb, enable_addons = get_login_info()
    if not ig_user_id:
        raise RuntimeError("IG_USER_ID is not set in .env")

    print(
        f"[publish_ig] Login mode: {'Facebook Login' if is_fb else 'Instagram Login'} "
        f"({host}) | ENABLE_CAPTION_ADDONS={enable_addons}"
    )

    clean_caption = sanitize_caption(caption)
    clean_alt = sanitize_alt_text(alt_text)
    clean_loc = sanitize_location_id(location_id)
    clean_audio = sanitize_audio_name(audio_name)
    trial_reels = (os.getenv("TRIAL_REELS") or "false").strip().lower() in {"1", "true", "yes", "on"}

    # Strictly gate Facebook-Login-only caption add-ons; mutually exclusive (poll OR comment prompt)
    poll_json = build_poll_attachment(poll_options) if (is_fb and enable_addons) else None
    send_comment_prompt = bool(is_fb and enable_addons and use_comment_prompt and not poll_json)
    extend_poll = bool(
        is_fb and enable_addons and poll_json
        and (os.getenv("EXTEND_POLL_DURATION") or "false").strip().lower() in {"1", "true", "yes", "on"}
    )

    temp_local: Path | None = None
    temp_cover_local: Path | None = None
    public_id: str | None = None
    cover_public_id: str | None = None
    uploader = None

    try:
        # 1. Pre-flight media checks & transforms
        if media_kind == "image":
            upload_path, temp_local = prepare_image(media_path)
            cover_upload_path = None
            thumb_offset_ms = None
        else:
            dur_ms = probe_video_duration_ms(media_path)
            if dur_ms is not None and dur_ms > MAX_REEL_DURATION_MS:
                raise ValueError(
                    f"Reel duration {dur_ms / 1000:.1f}s exceeds Instagram's 180s recommendation cutoff; aborting publish."
                )
            upload_path, temp_local = prepare_reel(media_path)
            if cover_image_path and Path(cover_image_path).exists():
                cover_upload_path, temp_cover_local = prepare_image(Path(cover_image_path), enforce_reel_cover=True)
                thumb_offset_ms = None
            else:
                cover_upload_path = None
                thumb_offset_ms = (
                    min(DEFAULT_THUMB_OFFSET_MS, max(0, dur_ms - 250)) if dur_ms is not None else DEFAULT_THUMB_OFFSET_MS
                )

        # 2. Rolling 24-hour quota check
        quota_usage, quota_total = check_publishing_quota(base_url, ig_user_id, token)

        # 3. Build payload fields
        placeholder_url = f"https://res.cloudinary.com/<cloud>/{resource_type}/upload/{CLOUDINARY_FOLDER}/{upload_path.name}"
        if media_kind == "image":
            container_payload: dict[str, Any] = {
                "image_url": placeholder_url,
                "caption": clean_caption,
            }
            if clean_alt:
                container_payload["alt_text"] = clean_alt
            if clean_loc:
                container_payload["location_id"] = clean_loc
            if poll_json:
                container_payload["poll_attachment"] = poll_json
                if extend_poll:
                    container_payload["is_poll_duration_extended"] = True
            elif send_comment_prompt:
                container_payload["is_comment_prompt_used"] = True
        else:
            container_payload = {
                "media_type": "REELS",
                "video_url": placeholder_url,
                "caption": clean_caption,
                "share_to_feed": True,
            }
            if cover_upload_path:
                container_payload["cover_url"] = (
                    f"https://res.cloudinary.com/<cloud>/image/upload/{CLOUDINARY_FOLDER}/{cover_upload_path.name}"
                )
            elif thumb_offset_ms is not None:
                container_payload["thumb_offset"] = thumb_offset_ms
            if clean_audio:
                container_payload["audio_name"] = clean_audio
            if clean_loc:
                container_payload["location_id"] = clean_loc
            if poll_json:
                container_payload["poll_attachment"] = poll_json
                if extend_poll:
                    container_payload["is_poll_duration_extended"] = True
            if trial_reels:
                container_payload["trial_params"] = {"graduation_strategy": "MANUAL"}

        if dry_run:
            ht_count = len(HASHTAG_TOKEN_RE.findall(clean_caption))
            meta_fields = [k for k in container_payload.keys() if k not in {"image_url", "video_url", "caption"}]
            print("\n[publish_ig] === DRY RUN — No Cloudinary upload or IG publish executed ===")
            print(f"  Endpoint        : POST {base_url}/{ig_user_id}/media")
            print(f"  Auth header     : Authorization: Bearer <redacted>")
            print(f"  Prepared file   : {upload_path} ({upload_path.stat().st_size:,} bytes)")
            if cover_upload_path:
                print(f"  Cover image     : {cover_upload_path} ({cover_upload_path.stat().st_size:,} bytes)")
            print(f"  Resource type   : {resource_type}")
            print(f"  Quota           : {quota_usage}/{quota_total} used")
            print(f"  Hashtag count   : {ht_count}/{MAX_HASHTAGS}")
            print(f"  Alt text        : {container_payload.get('alt_text')!r}")
            print(f"  Metadata fields : {meta_fields}")
            print(f"  Container body  :\n{json.dumps(container_payload, indent=2, ensure_ascii=False)}")
            print(f"  Publish step    : POST {base_url}/{ig_user_id}/media_publish {{'creation_id': '<container_id>'}}")
            print(f"  Cleanup step    : cloudinary.uploader.destroy('<public_id>', resource_type='{resource_type}')")
            return {
                "status": "dry_run",
                "media_kind": media_kind,
                "media_id": None,
                "quota_usage": quota_usage,
                "quota_total": quota_total,
                "hashtag_count": ht_count,
                "alt_text": container_payload.get("alt_text"),
                "metadata_fields": meta_fields,
                "container_payload": container_payload,
            }

        # 4. Upload to Cloudinary temporary folder
        uploader = configure_cloudinary()
        print(
            f"[publish_ig] Uploading {upload_path.name} to Cloudinary "
            f"(folder='{CLOUDINARY_FOLDER}', resource_type='{resource_type}')..."
        )
        upload_res = uploader.upload(str(upload_path), folder=CLOUDINARY_FOLDER, resource_type=resource_type)
        secure_url = str(upload_res["secure_url"])
        public_id = str(upload_res["public_id"])
        print(f"[publish_ig] Cloudinary uploaded: public_id={public_id}")

        cover_secure_url = None
        if cover_upload_path:
            c_res = uploader.upload(str(cover_upload_path), folder=CLOUDINARY_FOLDER, resource_type="image")
            cover_secure_url = str(c_res["secure_url"])
            cover_public_id = str(c_res["public_id"])
            print(f"[publish_ig] Cloudinary cover uploaded: public_id={cover_public_id}")

        # 5. Create IG container
        create_url = f"{base_url}/{ig_user_id}/media"
        req_body: dict[str, Any] = dict(container_payload)
        if media_kind == "image":
            req_body["image_url"] = secure_url
            if "is_comment_prompt_used" in req_body:
                req_body["is_comment_prompt_used"] = "true"
        else:
            req_body["video_url"] = secure_url
            req_body["share_to_feed"] = "true"
            if cover_secure_url:
                req_body["cover_url"] = cover_secure_url
            if "trial_params" in req_body:
                req_body["trial_params"] = json.dumps(req_body["trial_params"])

        resp = requests.post(create_url, headers=auth_headers(token), data=req_body, timeout=60)
        container_data = _check_graph_response(resp, "create media container")
        container_id = str(container_data.get("id") or "")
        if not container_id:
            raise RuntimeError(f"Container creation returned no id: {json.dumps(container_data)}")
        print(f"[publish_ig] Created IG container: id={container_id}")

        # 6. Wait for Reel processing
        if media_kind == "reel":
            wait_for_reel_container(base_url, container_id, token)

        # 7. Publish with idempotent timeout handling
        media_id = publish_container_idempotent(base_url, ig_user_id, container_id, token)
        permalink = fetch_media_permalink(base_url, media_id, token)
        print(f"[publish_ig] PERMALINK={permalink}")
        return {
            "status": "published",
            "media_kind": media_kind,
            "container_id": container_id,
            "media_id": media_id,
            "permalink": permalink,
            "quota_usage": quota_usage + 1,
            "quota_total": quota_total,
        }
    finally:
        if public_id and uploader is not None:
            try:
                destroy_res = uploader.destroy(public_id, resource_type=resource_type)
                print(
                    f"[publish_ig] Cloudinary cleanup ({resource_type}): "
                    f"public_id={public_id} result={destroy_res.get('result')}"
                )
            except Exception as exc:
                print(f"[publish_ig] WARN: Cloudinary cleanup failed for {public_id}: {redact_secrets(exc, max_len=180)}", file=sys.stderr)
        if cover_public_id and uploader is not None:
            try:
                destroy_res = uploader.destroy(cover_public_id, resource_type="image")
                print(
                    f"[publish_ig] Cloudinary cover cleanup (image): "
                    f"public_id={cover_public_id} result={destroy_res.get('result')}"
                )
            except Exception as exc:
                print(f"[publish_ig] WARN: Cloudinary cover cleanup failed for {cover_public_id}: {redact_secrets(exc, max_len=180)}", file=sys.stderr)
        for tmp in (temp_local, temp_cover_local):
            if tmp and tmp.exists():
                try:
                    tmp.unlink()
                    print(f"[publish_ig] Removed local temp file: {tmp.name}")
                except Exception as exc:
                    print(f"[publish_ig] WARN: Could not remove temp file {tmp}: {redact_secrets(exc, max_len=180)}", file=sys.stderr)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Publish branded Posts and Reels directly to Instagram via Cloudinary + Graph API."
    )
    parser.add_argument("--whoami", action="store_true", help="Verify IG_USER_ID, username, and token access.")
    parser.add_argument("--media", type=Path, help="Path to .png, .jpg, .jpeg, or .mp4 file.")
    parser.add_argument("--caption-file", type=Path, help="Path to UTF-8 caption text file.")
    parser.add_argument("--meta-json", type=Path, default=None, help="Optional sidecar .meta.json with alt_text/poll/cover/audio/venue.")
    parser.add_argument("--alt-text", type=str, default=None, help="Image alt text (<=1000 chars).")
    parser.add_argument("--location-id", type=str, default=None, help="Digits-only Meta location ID.")
    parser.add_argument("--poll-options-json", type=str, default=None, help='JSON list of 2-4 poll options (<=25 chars each).')
    parser.add_argument("--use-comment-prompt", action="store_true", help="Enable FB-Login comment prompt add-on (ignored if poll set).")
    parser.add_argument("--cover", type=Path, default=None, help="Optional 1080x1920 Reel cover image path.")
    parser.add_argument("--audio-name", type=str, default=None, help="Optional Reel audio label (<=60 chars).")
    parser.add_argument("--dry-run", action="store_true", help="Run pre-flight checks & quota check without uploading or publishing.")
    args = parser.parse_args()

    if args.whoami:
        return cmd_whoami()

    if not args.media:
        parser.error("--media is required unless --whoami is specified.")
    if not args.caption_file or not args.caption_file.exists():
        parser.error("--caption-file must point to an existing text file.")

    meta: dict[str, Any] = {}
    if args.meta_json and args.meta_json.exists():
        try:
            meta = json.loads(args.meta_json.read_text(encoding="utf-8"))
        except Exception as exc:
            print(f"[publish_ig] WARN: Could not parse --meta-json ({redact_secrets(exc, max_len=180)})", file=sys.stderr)

    alt_text = args.alt_text or meta.get("alt_text")
    location_id = args.location_id or meta.get("location_id") or lookup_location_id(meta.get("venue_hint"))
    audio_name = args.audio_name or meta.get("audio_label") or meta.get("audio_name")
    cover_path = args.cover or (Path(meta["cover_image_path"]) if meta.get("cover_image_path") else None)

    poll_options = None
    if args.poll_options_json:
        poll_options = json.loads(args.poll_options_json)
    elif meta.get("poll_question_options"):
        poll_options = meta.get("poll_question_options")

    caption = args.caption_file.read_text(encoding="utf-8").strip()
    publish_media(
        args.media,
        caption,
        alt_text=alt_text,
        location_id=location_id,
        poll_options=poll_options,
        use_comment_prompt=args.use_comment_prompt,
        cover_image_path=cover_path,
        audio_name=audio_name,
        dry_run=args.dry_run,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
