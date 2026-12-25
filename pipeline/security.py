"""Secret redaction helper for safe logging in public CI (GitHub Actions).

Scrubs:
  - Every non-empty env var value (len >= 6) whose name looks secret (KEY/TOKEN/SECRET/GIST_ID/CLOUD_NAME/PASSWORD)
    in both raw and URL-encoded forms.
  - Common query/header credential patterns: token=, key=, api_key=, access_token=, Bearer <...>.
"""

from __future__ import annotations

import os
import re
from urllib.parse import quote

SECRET_NAME_HINTS = ("KEY", "TOKEN", "SECRET", "GIST_ID", "PASSWORD", "CLOUD_NAME")
PATTERN_SCRUBS = [
    (re.compile(r"(?i)(token=)[^&\s'\"]+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)(api_key=)[^&\s'\"]+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)(access_token=)[^&\s'\"]+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)([?&]key=)[^&\s'\"]+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._\-~+/=]+"), r"\1[REDACTED]"),
]


def _collect_secret_values() -> list[str]:
    vals: set[str] = set()
    for name, raw in os.environ.items():
        if not any(hint in name.upper() for hint in SECRET_NAME_HINTS):
            continue
        val = (raw or "").strip()
        if len(val) >= 6:
            vals.add(val)
            enc = quote(val, safe="")
            if enc != val:
                vals.add(enc)
    # Replace longest values first so partial overlaps don't leave remnants
    return sorted(vals, key=len, reverse=True)


def redact_secrets(text: object, max_len: int | None = None) -> str:
    """Return a secret-scrubbed string safe for public Actions logs."""
    s = str(text if text is not None else "")
    for secret in _collect_secret_values():
        if secret in s:
            s = s.replace(secret, "[REDACTED]")
    for pat, repl in PATTERN_SCRUBS:
        s = pat.sub(repl, s)
    if max_len is not None and len(s) > max_len:
        s = s[:max_len] + "…"
    return s
