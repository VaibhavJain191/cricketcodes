"""Voiceover generation + word-level timestamp alignment for Cricket IG Studio.

1. Reads spoken script from output/plan.json
2. Synthesizes speech to output/voiceover.mp3:
   - Primary: ElevenLabs API (if ELEVENLABS_API_KEY is set in .env)
   - Fallback: edge-tts (free neural TTS)
3. Runs faster-whisper with word_timestamps=True to export output/timestamps.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests
from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parent.parent
OUTPUT_DIR = ROOT_DIR / "output"
DEFAULT_PLAN = OUTPUT_DIR / "plan.json"
DEFAULT_AUDIO = OUTPUT_DIR / "voiceover.mp3"
DEFAULT_TIMESTAMPS = OUTPUT_DIR / "timestamps.json"

load_dotenv(ROOT_DIR / ".env")


def synthesize_elevenlabs(script: str, audio_path: Path) -> str:
    api_key = os.getenv("ELEVENLABS_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("ELEVENLABS_API_KEY is not configured.")

    voice_id = os.getenv("ELEVENLABS_VOICE_ID", "pNInz6obpgDQGcFmaJgB").strip()
    model_id = os.getenv("ELEVENLABS_MODEL_ID", "eleven_multilingual_v2").strip()
    url = f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}"

    headers = {
        "xi-api-key": api_key,
        "Content-Type": "application/json",
        "Accept": "audio/mpeg",
    }
    payload = {
        "text": script,
        "model_id": model_id,
        "voice_settings": {
            "stability": 0.45,
            "similarity_boost": 0.80,
            "style": 0.35,
            "use_speaker_boost": True,
        },
    }

    resp = requests.post(url, headers=headers, json=payload, timeout=60)
    resp.raise_for_status()
    audio_path.parent.mkdir(parents=True, exist_ok=True)
    audio_path.write_bytes(resp.content)
    return f"elevenlabs:{voice_id}"


async def _edge_tts_save(script: str, voice: str, audio_path: Path) -> None:
    import edge_tts

    communicate = edge_tts.Communicate(script, voice=voice, rate="+6%")
    audio_path.parent.mkdir(parents=True, exist_ok=True)
    await communicate.save(str(audio_path))


def synthesize_edge_tts(script: str, audio_path: Path) -> str:
    voice = os.getenv("EDGE_TTS_VOICE", "en-IN-PrabhatNeural").strip()
    try:
        asyncio.run(_edge_tts_save(script, voice, audio_path))
    except ImportError as exc:
        raise RuntimeError(
            "edge-tts is not installed. Run: pip install edge-tts"
        ) from exc
    return f"edge-tts:{voice}"


def transcribe_with_faster_whisper(audio_path: Path) -> dict[str, Any]:
    try:
        from faster_whisper import WhisperModel
    except ImportError as exc:
        raise RuntimeError(
            "faster-whisper is not installed. Run: pip install faster-whisper"
        ) from exc

    model_size = os.getenv("WHISPER_MODEL", "base").strip()
    device = os.getenv("WHISPER_DEVICE", "cpu").strip()
    compute_type = os.getenv("WHISPER_COMPUTE_TYPE", "int8").strip()

    print(f"[voice_sync] Loading faster-whisper ({model_size}, {device}, {compute_type})...")
    model = WhisperModel(model_size, device=device, compute_type=compute_type)
    segments, info = model.transcribe(
        str(audio_path),
        word_timestamps=True,
        vad_filter=True,
    )

    words: list[dict[str, Any]] = []
    full_segments: list[dict[str, Any]] = []
    for seg in segments:
        seg_words: list[dict[str, Any]] = []
        for w in seg.words or []:
            cleaned = w.word.strip()
            if not cleaned:
                continue
            entry = {
                "word": cleaned,
                "start": round(float(w.start), 3),
                "end": round(float(w.end), 3),
                "probability": round(float(getattr(w, "probability", 1.0)), 3),
            }
            words.append(entry)
            seg_words.append(entry)
        full_segments.append(
            {
                "start": round(float(seg.start), 3),
                "end": round(float(seg.end), 3),
                "text": seg.text.strip(),
                "words": seg_words,
            }
        )

    duration = round(float(getattr(info, "duration", 0.0) or (words[-1]["end"] if words else 0.0)), 3)
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "alignment_engine": f"faster-whisper:{model_size}",
        "language": getattr(info, "language", "en"),
        "duration_seconds": duration,
        "word_count": len(words),
        "words": words,
        "segments": full_segments,
    }


def estimate_word_timestamps(script: str, total_duration: float) -> dict[str, Any]:
    """Generate estimated word-level timings when offline / before TTS packages are installed."""
    raw_words = [w for w in script.split() if w.strip()]
    if not raw_words:
        return {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "alignment_engine": "estimated",
            "language": "en",
            "duration_seconds": total_duration,
            "word_count": 0,
            "words": [],
            "segments": [],
        }

    # Slight extra weight for longer words and trailing punctuation pauses
    weights: list[float] = []
    for w in raw_words:
        alpha = re.sub(r"[^A-Za-z0-9]", "", w)
        weight = max(1.0, len(alpha) * 0.28 + 0.75)
        if w.endswith((".", "!", "?")):
            weight += 0.9
        elif w.endswith((",", ";", ":", "—")):
            weight += 0.45
        weights.append(weight)

    lead_in = 0.25
    usable = max(1.0, total_duration - lead_in - 0.35)
    weight_sum = sum(weights)
    cursor = lead_in
    words: list[dict[str, Any]] = []

    for w, wt in zip(raw_words, weights):
        dur = (wt / weight_sum) * usable
        start = round(cursor, 3)
        end = round(cursor + dur * 0.92, 3)
        words.append(
            {
                "word": w,
                "start": start,
                "end": max(start + 0.08, end),
                "probability": 1.0,
            }
        )
        cursor += dur

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "alignment_engine": "estimated",
        "language": "en",
        "duration_seconds": round(float(total_duration), 3),
        "word_count": len(words),
        "words": words,
        "segments": [
            {
                "start": words[0]["start"],
                "end": words[-1]["end"],
                "text": script,
                "words": words,
            }
        ],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Synthesize voiceover and export word timestamps.")
    parser.add_argument("--plan", type=Path, default=DEFAULT_PLAN, help="Path to plan.json.")
    parser.add_argument("--audio", type=Path, default=DEFAULT_AUDIO, help="Output audio path.")
    parser.add_argument("--output", type=Path, default=DEFAULT_TIMESTAMPS, help="Output timestamps.json.")
    parser.add_argument(
        "--tts",
        choices=["auto", "elevenlabs", "edge-tts"],
        default="auto",
        help="TTS engine selection.",
    )
    parser.add_argument(
        "--estimate-only",
        action="store_true",
        help="Skip TTS/Whisper and generate estimated word timestamps from plan.json.",
    )
    args = parser.parse_args()

    if not args.plan.exists():
        print(f"[voice_sync] ERROR: plan.json not found: {args.plan}", file=sys.stderr)
        return 1

    plan = json.loads(args.plan.read_text(encoding="utf-8"))
    script = plan.get("script", "").strip()
    if not script:
        print("[voice_sync] ERROR: plan.json has an empty 'script' field.", file=sys.stderr)
        return 1

    duration_hint = float(plan.get("duration_seconds", 20.0))

    if args.estimate_only:
        payload = estimate_word_timestamps(script, duration_hint)
        payload["tts_engine"] = "none (estimate-only)"
        payload["audio_file"] = None
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"[voice_sync] Saved estimated {payload['word_count']} word timestamps -> {args.output}")
        return 0

    tts_used = ""
    if args.tts in ("auto", "elevenlabs") and os.getenv("ELEVENLABS_API_KEY", "").strip():
        try:
            tts_used = synthesize_elevenlabs(script, args.audio)
            print(f"[voice_sync] Synthesized audio via {tts_used} -> {args.audio}")
        except Exception as exc:
            if args.tts == "elevenlabs":
                print(f"[voice_sync] ERROR: ElevenLabs failed: {exc}", file=sys.stderr)
                return 1
            print(f"[voice_sync] WARN: ElevenLabs failed ({exc}), falling back to edge-tts...")

    if not tts_used:
        try:
            tts_used = synthesize_edge_tts(script, args.audio)
            print(f"[voice_sync] Synthesized audio via {tts_used} -> {args.audio}")
        except Exception as exc:
            print(f"[voice_sync] ERROR: TTS failed: {exc}", file=sys.stderr)
            return 1

    try:
        payload = transcribe_with_faster_whisper(args.audio)
    except Exception as exc:
        print(f"[voice_sync] ERROR: faster-whisper failed: {exc}", file=sys.stderr)
        return 1

    payload["tts_engine"] = tts_used
    payload["audio_file"] = str(args.audio.relative_to(ROOT_DIR)).replace("\\", "/")

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    print(
        f"[voice_sync] Exported {payload['word_count']} exact word timestamps "
        f"({payload['duration_seconds']}s) -> {args.output}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
