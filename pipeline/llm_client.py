"""Shared LLM client with automatic Gemini multi-model fallback chain + secret-safe logging.

Uses the `x-goog-api-key` HTTP header (never `?key=` in URL query strings) so API keys
cannot leak into exception strings or public GitHub Actions logs.
"""

from __future__ import annotations

import base64
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

import requests
from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parent.parent
load_dotenv(ROOT_DIR / ".env")

try:
    from pipeline.security import redact_secrets
except ImportError:
    from security import redact_secrets

DEFAULT_GEMINI_MODELS = [
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-3.5-flash",
    "gemini-4-hydrogen",
    "gemini-helium",
]
FAILOVER_STATUS_CODES = {404, 429, 500, 502, 503, 504}
PRIMARY_TIMEOUT_SECONDS = 20
FINAL_TIMEOUT_SECONDS = 25
MAX_ERROR_BODY_CHARS = 180


def get_gemini_models() -> list[str]:
    raw = (os.getenv("GEMINI_MODELS") or "").strip()
    if raw:
        models = [m.strip() for m in raw.split(",") if m.strip()]
        if models:
            return models

    single = (os.getenv("GEMINI_MODEL") or "").strip()
    if single:
        return [single] + [m for m in DEFAULT_GEMINI_MODELS if m != single]

    return list(DEFAULT_GEMINI_MODELS)


def extract_json(text: str) -> dict[str, Any]:
    cleaned = text.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, flags=re.S)
    if fence:
        cleaned = fence.group(1).strip()
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start >= 0 and end > start:
            return json.loads(cleaned[start : end + 1])
        raise


def _call_gemini_chain(
    system_prompt: str,
    user_prompt: str,
    temperature: float = 0.45,
    image_bytes: bytes | None = None,
    image_mime_type: str = "image/jpeg",
    timeout: int | None = None,
) -> dict[str, Any]:
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is not configured in .env")

    models = get_gemini_models()
    parts: list[dict[str, Any]] = []
    if image_bytes:
        parts.append(
            {
                "inline_data": {
                    "mime_type": image_mime_type or "image/jpeg",
                    "data": base64.b64encode(image_bytes).decode("ascii"),
                }
            }
        )
    parts.append({"text": user_prompt})

    payload = {
        "system_instruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"parts": parts}],
        "generationConfig": {
            "temperature": temperature,
            "responseMimeType": "application/json",
        },
    }
    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": api_key,
    }

    errors: list[str] = []
    for idx, model in enumerate(models):
        is_last = idx == len(models) - 1
        req_timeout = timeout if timeout is not None else (FINAL_TIMEOUT_SECONDS if is_last else PRIMARY_TIMEOUT_SECONDS)
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

        try:
            resp = requests.post(url, headers=headers, json=payload, timeout=req_timeout)
        except (requests.exceptions.ReadTimeout, requests.exceptions.ConnectionError) as exc:
            reason = redact_secrets(f"{type(exc).__name__} (timeout={req_timeout}s)")
            errors.append(f"{model}: {reason}")
            if not is_last:
                print(
                    f"[llm] Failed {model} ({reason}). Switching to {models[idx + 1]}...",
                    file=sys.stderr,
                    flush=True,
                )
                continue
            print(f"[llm] Final model {model} failed ({reason}).", file=sys.stderr, flush=True)
            raise RuntimeError(redact_secrets(f"All Gemini models failed: {'; '.join(errors)}")) from exc

        if resp.status_code != 200:
            snippet = redact_secrets(resp.text.replace("\n", " "), max_len=MAX_ERROR_BODY_CHARS)
            errors.append(f"{model}: HTTP {resp.status_code} ({snippet})")
            print(
                f"[llm] Failed {model} (HTTP {resp.status_code}): {snippet}",
                file=sys.stderr,
                flush=True,
            )
            if resp.status_code in FAILOVER_STATUS_CODES and not is_last:
                print(
                    f"[llm] Switching from {model} to {models[idx + 1]}...",
                    file=sys.stderr,
                    flush=True,
                )
                continue
            raise RuntimeError(f"Gemini {model} failed HTTP {resp.status_code}: {snippet}")

        data = resp.json()
        raw_text = data["candidates"][0]["content"]["parts"][0]["text"]
        parsed = extract_json(raw_text)
        print(f"[llm] Success using: {model}", flush=True)
        return parsed

    raise RuntimeError(redact_secrets(f"All Gemini models failed: {'; '.join(errors)}"))


def _call_openai(
    system_prompt: str,
    user_prompt: str,
    temperature: float = 0.45,
) -> dict[str, Any]:
    api_key = os.getenv("OPENAI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY is not configured in .env")

    model = (os.getenv("OPENAI_MODEL") or "gpt-4o-mini").strip() or "gpt-4o-mini"
    url = "https://api.openai.com/v1/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": model,
        "temperature": temperature,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    resp = requests.post(url, headers=headers, json=payload, timeout=FINAL_TIMEOUT_SECONDS)
    if resp.status_code != 200:
        snippet = redact_secrets(resp.text.replace("\n", " "), max_len=MAX_ERROR_BODY_CHARS)
        print(f"[llm] OpenAI {model} returned HTTP {resp.status_code}: {snippet}", file=sys.stderr, flush=True)
        raise RuntimeError(f"OpenAI {model} failed HTTP {resp.status_code}: {snippet}")

    raw_text = resp.json()["choices"][0]["message"]["content"]
    parsed = extract_json(raw_text)
    print(f"[llm] Success using: openai:{model}", flush=True)
    return parsed


def call_llm_json(
    system_prompt: str,
    user_prompt: str,
    provider: str = "gemini",
    temperature: float = 0.45,
    image_bytes: bytes | None = None,
    image_mime_type: str = "image/jpeg",
    timeout: int | None = None,
) -> dict[str, Any]:
    if provider == "gemini":
        return _call_gemini_chain(
            system_prompt,
            user_prompt,
            temperature=temperature,
            image_bytes=image_bytes,
            image_mime_type=image_mime_type,
            timeout=timeout,
        )
    if provider == "openai":
        return _call_openai(system_prompt, user_prompt, temperature=temperature)
    raise RuntimeError(f"Unsupported LLM provider: {provider}")
