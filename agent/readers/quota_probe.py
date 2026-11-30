#!/usr/bin/env python3
"""Live vendor-quota probe: Claude, Codex, Copilot, Gemini CLI, Kimi CLI.

Each of these tools already has its own OAuth login on the developer's
machine, and each vendor exposes an undocumented HTTP endpoint that answers
"how much of my quota have I used" for that same login. Nothing in the OTLP
signal any of these tools export carries that number -- Claude Code's own
metrics say what a *request* cost, never how close the account's 5-hour or
weekly cap is. This reader closes that gap on a schedule (cron/launchd, same
cadence as `agent/readers/local_usage.py`), reading each tool's own stored
credential and uploading only the resulting quota numbers -- never a token,
never an email beyond what the ingest key already implies, never anything
from the response body but the four fields a quota bar needs.

Ported from CodeBurn (MIT) -- which vendor endpoint each tool exposes, which
file (or macOS Keychain item) each tool's own login writes its credential to,
the Keychain hex-encoding quirk, and the pace-projection guards in
`backend/quota/pace.py` -- as ideas, not as code; see LICENSING.md's CodeBurn
section for the full notice. One CodeBurn rule is load-bearing here rather
than cosmetic: **never spend a single-use refresh token**. Codex's
`refresh_token` is consumed the instant it is used, so a probe that called
the refresh endpoint on its own schedule could invalidate the very session
the developer is using Codex in. Every provider below therefore does the
same thing on a 401: re-read the credential file (and, for Claude, the
Keychain) once, on the chance the owning CLI already rotated it in the
background, and report `unauthorized` if it did not. This file never calls a
vendor's token-refresh endpoint, for any provider, under any circumstance.

Same operating rules as `local_usage.py` and `agent/hooks/cc_context.py`:
stdlib only, every external call bounded by a timeout, every failure
swallowed, `exit 0` unconditionally. A cron job that throws a traceback into
a developer's mailbox is a nuisance; a probe that hangs a laptop's cron slot
because a vendor endpoint never answers is worse. `--status` exists so an
operator can trust what actually happened without reading a log.

Privacy (CLAUDE.md invariant 9, and this feature's own brief): the only
things this file ever reads out of a response body are a used amount, a
limit, and a reset time. Every parse is defensive -- these are undocumented
endpoints that can change shape with no notice -- and every error message is
sanitised before it is ever printed, the same redaction CodeBurn's own
`sanitizeError` applies, because an exception raised by an HTTP client can
embed the bearer token that just failed to authenticate.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import platform
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

SCHEMA_VERSION = 1
USER_AGENT = f"tokenomics-quota-probe/{SCHEMA_VERSION}"

STATE_DIR = Path(os.environ.get("TOKENOMICS_STATE_DIR") or Path.home() / ".claude" / "tokenomics")
SPOOL_PATH = STATE_DIR / "quota-spool.jsonl"

# Five providers, at most four windows each -- this file never spools more
# than a couple of KB per run, so the ceiling exists only to stop a stuck
# backend from filling a disk over months, not to bound a normal run.
SPOOL_MAX_BYTES = 500_000
UPLOAD_BATCH_SIZE = 50
UPLOAD_TIMEOUT_S = 15
REQUEST_TIMEOUT_S = float(os.environ.get("TOKENOMICS_QUOTA_TIMEOUT_S") or 10)
KEYCHAIN_TIMEOUT_S = float(os.environ.get("TOKENOMICS_QUOTA_KEYCHAIN_TIMEOUT_S") or 10)

TOKENOMICS_ENDPOINT_ENV = "TOKENOMICS_ENDPOINT"
TOKENOMICS_TOKEN_ENV = "TOKENOMICS_TOKEN"  # noqa: S105 -- the env var's NAME, not a credential

PROVIDERS = ("claude", "codex", "copilot", "gemini", "kimi")
WINDOW_KINDS = ("five_hour", "weekly", "monthly", "credits")

# Every default overridable, matching local_usage.py's TOKENOMICS_CURSOR_DB-style
# convention -- for a laptop with a nonstandard layout, and for tests, which
# point every one of the *_QUOTA_ENDPOINT variables at a throwaway local
# HTTP server instead of the real vendor host.
CLAUDE_CREDENTIAL_PATH = Path(
    os.environ.get("TOKENOMICS_CLAUDE_CREDENTIALS")
    or (Path.home() / ".claude" / ".credentials.json")
)
CLAUDE_ENDPOINT = os.environ.get("TOKENOMICS_CLAUDE_QUOTA_ENDPOINT") or (
    "https://api.anthropic.com/api/oauth/usage"
)
CLAUDE_KEYCHAIN_SERVICE = "Claude Code-credentials"

CODEX_AUTH_PATH = Path(
    os.environ.get("TOKENOMICS_CODEX_AUTH") or (Path.home() / ".codex" / "auth.json")
)
CODEX_ENDPOINT = os.environ.get("TOKENOMICS_CODEX_QUOTA_ENDPOINT") or (
    "https://chatgpt.com/backend-api/wham/usage"
)

COPILOT_HOSTS_PATH = Path(
    os.environ.get("TOKENOMICS_COPILOT_HOSTS")
    or (Path.home() / ".config" / "github-copilot" / "hosts.json")
)
COPILOT_APPS_PATH = Path(
    os.environ.get("TOKENOMICS_COPILOT_APPS")
    or (Path.home() / ".config" / "github-copilot" / "apps.json")
)
COPILOT_ENDPOINT = os.environ.get("TOKENOMICS_COPILOT_QUOTA_ENDPOINT") or (
    "https://api.github.com/copilot_internal/user"
)
COPILOT_HEADERS = {
    "Accept": "application/json",
    "Editor-Version": "vscode/1.96.2",
    "Editor-Plugin-Version": "copilot-chat/0.26.7",
    "User-Agent": "GitHubCopilotChat/0.26.7",
    "X-Github-Api-Version": "2025-04-01",
}

GEMINI_CREDENTIAL_PATH = Path(
    os.environ.get("TOKENOMICS_GEMINI_CREDENTIALS")
    or (Path.home() / ".gemini" / "oauth_creds.json")
)
GEMINI_ENDPOINT = os.environ.get("TOKENOMICS_GEMINI_QUOTA_ENDPOINT") or (
    "https://cloudcode-pa.googleapis.com/v1internal"
)

KIMI_HOME = Path(os.environ.get("KIMI_CODE_HOME") or (Path.home() / ".kimi-code"))
KIMI_CREDENTIAL_PATH = Path(
    os.environ.get("TOKENOMICS_KIMI_CREDENTIALS") or (KIMI_HOME / "credentials" / "kimi-code.json")
)
KIMI_ENDPOINT = (
    os.environ.get("TOKENOMICS_KIMI_QUOTA_ENDPOINT") or "https://api.kimi.com/coding/v1/usages"
)


# ---------------------------------------------------------------------------
# small utilities
# ---------------------------------------------------------------------------


def now_epoch() -> float:
    return time.time()


def _as_float(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return float(value) if math.isfinite(value) else None
    if isinstance(value, str) and value.strip():
        try:
            parsed = float(value)
        except ValueError:
            return None
        return parsed if math.isfinite(parsed) else None
    return None


def _parse_iso_timestamp(value: object) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.timestamp()


def _parse_epoch_timestamp(value: object) -> float | None:
    parsed = _as_float(value)
    if parsed is None or parsed <= 0:
        return None
    return parsed


def _parse_reset(value: object) -> float | None:
    """Reset stamps arrive as ISO-8601 or epoch seconds, string or number --
    the same leniency Kimi's own menubar client applies (LICENSING.md)."""
    if value is None:
        return None
    if isinstance(value, int | float):
        return _parse_epoch_timestamp(value)
    if isinstance(value, str) and value.strip():
        text = value.strip()
        if re.fullmatch(r"\d+(\.\d+)?", text):
            return _parse_epoch_timestamp(float(text))
        return _parse_iso_timestamp(text)
    return None


def _bucket_window_kind(seconds: float | None) -> str:
    """Coarse duration -> our closed four-kind vocabulary.

    No provider documents which of our four kinds its window is; this is a
    judgement call, applied uniformly. <=6h -> five_hour (matching the pace
    guard's own ETA-suppression boundary in backend/quota/pace.py is not a
    coincidence: a window too short for a defensible linear ETA is short
    enough to call `five_hour` here too), <=10 days -> weekly, longer ->
    monthly. A window with no known length at all defaults to weekly, the
    middle of the three -- neither claiming an urgency `five_hour` implies
    nor an ampleness `monthly` implies.
    """
    if seconds is None or seconds <= 0:
        return "weekly"
    if seconds <= 6 * 3600:
        return "five_hour"
    if seconds <= 10 * 86400:
        return "weekly"
    return "monthly"


def _kimi_window_seconds(duration: object, time_unit: object) -> float | None:
    value = _as_float(duration)
    if value is None or not isinstance(time_unit, str) or not time_unit:
        return None
    unit = time_unit.lower().removeprefix("time_unit_").rstrip("s")
    multiplier = {
        "minute": 60,
        "hour": 3600,
        "day": 86400,
        "week": 604800,
        "month": 2592000,
    }.get(unit)
    return None if multiplier is None else value * multiplier


_REDACT_PATTERNS = [
    re.compile(r"Bearer\s+\S+", re.IGNORECASE),
    re.compile(r"sk-ant-[A-Za-z0-9_-]+"),
    re.compile(r"sk-[A-Za-z0-9_-]+"),
    re.compile(r"ya29\.[A-Za-z0-9._-]+"),
    re.compile(r"gh[opusr]_[A-Za-z0-9_]+"),
    re.compile(r"eyJ[A-Za-z0-9._-]+"),
]


def _sanitize_error(text: str) -> str:
    """Ported from CodeBurn's `sanitizeError` (LICENSING.md). The only
    diagnostic sink for a failed request is a stderr line, and a raw
    exception message from an HTTP client can embed the bearer token that
    just failed to authenticate."""
    out = text.replace("\x00", "")
    for pattern in _REDACT_PATTERNS:
        out = pattern.sub("[REDACTED]", out)
    return out[:240]


def _record(
    provider: str,
    window_kind: str,
    used: float,
    limit_value: float | None,
    resets_at: float | None,
    captured_at: float,
) -> dict:
    return {
        "provider": provider,
        "window_kind": window_kind,
        "used": used,
        "limit": limit_value,
        "resets_at": resets_at,
        "captured_at": captured_at,
        "source": "live",
    }


def _read_credential_file(path: Path, max_bytes: int = 65_536) -> str | None:
    """Reads a small local credential file defensively.

    Refuses a symlink -- a credential path has no business being redirected
    outside the tool's own config directory -- and anything larger than a
    plausible OAuth blob, mirroring the caution CodeBurn's own
    `readSecureFile` applies to this exact class of file (behaviour ported,
    not the code -- see LICENSING.md).
    """
    try:
        if path.is_symlink() or not path.is_file():
            return None
        if path.stat().st_size > max_bytes:
            return None
        return path.read_text(encoding="utf-8")
    except OSError:
        return None


_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")


def _decode_keychain_value(raw: str) -> str:
    """`security -w` hex-encodes a payload it cannot hand back as a clean
    C-string, which is exactly what happens to Claude Code's line-wrapped
    JSON blob. Ported from CodeBurn's `decodeKeychainValue` (LICENSING.md):
    real credential JSON always has a non-hex character like `{`, so an
    all-hex, even-length payload is unambiguously a hex dump."""
    trimmed = raw.strip()
    if len(trimmed) >= 2 and len(trimmed) % 2 == 0 and _HEX_RE.match(trimmed):
        try:
            return bytes.fromhex(trimmed).decode("utf-8")
        except ValueError:
            return raw
    return raw


def _security_find_generic_password(service: str, account: str | None) -> tuple[str, str | None]:
    """Reads one macOS Keychain generic-password item via /usr/bin/security.

    Returns `("found", value)`, `("not_found", None)` or `("access_denied",
    None)`. Bounded: an unattended cron machine that hangs on a Keychain
    consent dialog is worse off than one that gives up and reports
    `unreachable` -- this never waits the ~90s an interactive app might.
    """
    if platform.system() != "Darwin":
        return "not_found", None
    args = ["/usr/bin/security", "find-generic-password", "-s", service]
    if account:
        args += ["-a", account]
    args.append("-w")
    try:
        result = subprocess.run(  # noqa: S603 -- fixed absolute path, static args
            args, capture_output=True, text=True, timeout=KEYCHAIN_TIMEOUT_S
        )
    except (OSError, subprocess.TimeoutExpired):
        return "access_denied", None
    if result.returncode == 0 and result.stdout.strip():
        return "found", _decode_keychain_value(result.stdout)
    # exit 44 / "could not be found" is a genuine miss; anything else
    # (interaction not allowed, denied, or the timeout above) means the item
    # exists but access was not granted, so it must not be equated with
    # "never had one".
    stderr = (result.stderr or "").lower()
    if result.returncode == 44 or "could not be found" in stderr:
        return "not_found", None
    return "access_denied", None


def _http_request(
    method: str, url: str, *, headers: dict, body: bytes | None = None
) -> tuple[int | None, dict | None]:
    """Every network call in this file goes through here: one place that
    bounds the timeout and folds urllib's exception zoo into `(None, None)`
    -- a probe that can hang or crash a cron job is worse than one that
    reports `unreachable`."""
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_S) as response:
            raw = response.read(1_000_000)
            status = response.status
    except urllib.error.HTTPError as exc:
        status = exc.code
        try:
            raw = exc.read(1_000_000)
        except OSError:
            raw = b""
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return None, None

    try:
        parsed = json.loads(raw.decode("utf-8")) if raw else {}
    except (ValueError, UnicodeDecodeError):
        parsed = None
    return status, parsed


# ---------------------------------------------------------------------------
# Claude -- ~/.claude/.credentials.json or the macOS Keychain, POST/GET
# api.anthropic.com/api/oauth/usage
# ---------------------------------------------------------------------------


def _parse_claude_credential(raw: str) -> dict | None:
    # A Keychain dump of this same JSON blob line-wraps; harmless to
    # normalise a plain file read the same way.
    cleaned = re.sub(r"\n[ \t]*", "", raw.replace("\r", ""))
    try:
        parsed = json.loads(cleaned)
    except ValueError:
        return None
    oauth = parsed.get("claudeAiOauth") if isinstance(parsed, dict) else None
    if not isinstance(oauth, dict):
        return None
    token = oauth.get("accessToken")
    if not isinstance(token, str) or not token:
        return None
    return {"access_token": token}


def _claude_credential() -> dict | None:
    raw = _read_credential_file(CLAUDE_CREDENTIAL_PATH)
    if raw:
        credential = _parse_claude_credential(raw)
        if credential:
            return credential

    user = os.environ.get("USER")
    # Claude Code has written this item under both the user account (2.1.x)
    # and an older hardcoded account; a user-scoped miss falls through to
    # the service-only lookup rather than reporting disconnected.
    for account in [user, None] if user else [None]:
        status, value = _security_find_generic_password(CLAUDE_KEYCHAIN_SERVICE, account)
        if status == "found" and value:
            credential = _parse_claude_credential(value)
            if credential:
                return credential
        if status == "access_denied":
            break
    return None


def probe_claude() -> dict:
    now = now_epoch()
    credential = _claude_credential()
    if credential is None:
        return {"status": "unreachable", "records": []}

    def _fetch(token: str) -> tuple[int | None, dict | None]:
        return _http_request(
            "GET",
            CLAUDE_ENDPOINT,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
                "anthropic-beta": "oauth-2025-04-20",
                # Undocumented endpoint; identifies as the client whose
                # traffic it mirrors, the same choice CodeBurn makes for the
                # same reason (LICENSING.md) -- this is the account's own
                # login asking about its own quota, never anyone else's.
                "User-Agent": "claude-code/2.1.0",
            },
        )

    status, body = _fetch(credential["access_token"])
    if status == 401:
        # Never call a refresh endpoint ourselves; only ever re-read what
        # Claude Code's own login flow already rotated on disk.
        reread = _claude_credential()
        if not reread or reread["access_token"] == credential["access_token"]:
            return {"status": "unauthorized", "records": []}
        credential = reread
        status, body = _fetch(credential["access_token"])

    if status is None:
        return {"status": "unreachable", "records": []}
    if status == 401:
        return {"status": "unauthorized", "records": []}
    if status != 200 or not isinstance(body, dict):
        return {"status": "shape-changed", "records": []}

    records = []
    for window_kind, key in (("five_hour", "five_hour"), ("weekly", "seven_day")):
        window = body.get(key)
        if not isinstance(window, dict):
            continue
        used = _as_float(window.get("utilization"))
        if used is None:
            continue
        resets_at = _parse_iso_timestamp(window.get("resets_at"))
        records.append(_record("claude", window_kind, used, 100.0, resets_at, now))

    return {"status": "ok" if records else "shape-changed", "records": records}


# ---------------------------------------------------------------------------
# Codex -- ~/.codex/auth.json, GET chatgpt.com/backend-api/wham/usage
# ---------------------------------------------------------------------------


def _codex_auth() -> dict | None:
    raw = _read_credential_file(CODEX_AUTH_PATH)
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(parsed, dict) or parsed.get("auth_mode") != "chatgpt":
        return None
    tokens = parsed.get("tokens")
    if not isinstance(tokens, dict):
        return None
    token = tokens.get("access_token")
    if not isinstance(token, str) or not token:
        return None
    account_id = tokens.get("account_id")
    return {"access_token": token, "account_id": account_id if isinstance(account_id, str) else ""}


def probe_codex() -> dict:
    now = now_epoch()
    credential = _codex_auth()
    if credential is None:
        return {"status": "unreachable", "records": []}

    def _fetch(cred: dict) -> tuple[int | None, dict | None]:
        headers = {
            "Authorization": f"Bearer {cred['access_token']}",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        }
        if cred.get("account_id"):
            headers["ChatGPT-Account-Id"] = cred["account_id"]
        return _http_request("GET", CODEX_ENDPOINT, headers=headers)

    status, body = _fetch(credential)
    if status == 401:
        # ~/.codex/auth.json's refresh_token is single-use: spending it here
        # would race the Codex CLI's own next login and could strand the
        # developer signed out mid-session. Only ever re-read what the CLI
        # already rotated on disk.
        reread = _codex_auth()
        if not reread or reread["access_token"] == credential["access_token"]:
            return {"status": "unauthorized", "records": []}
        credential = reread
        status, body = _fetch(credential)

    if status is None:
        return {"status": "unreachable", "records": []}
    if status == 401:
        return {"status": "unauthorized", "records": []}
    if status != 200 or not isinstance(body, dict):
        return {"status": "shape-changed", "records": []}

    records = []
    rate_limit = body.get("rate_limit")
    if isinstance(rate_limit, dict):
        for window_key in ("primary_window", "secondary_window"):
            entry = rate_limit.get(window_key)
            if not isinstance(entry, dict):
                continue
            used = _as_float(entry.get("used_percent"))
            if used is None:
                continue
            window_seconds = _as_float(entry.get("limit_window_seconds"))
            resets_at = _parse_epoch_timestamp(entry.get("reset_at"))
            records.append(
                _record("codex", _bucket_window_kind(window_seconds), used, 100.0, resets_at, now)
            )

    spend_control = body.get("spend_control")
    if isinstance(spend_control, dict):
        limit_value = _as_float(spend_control.get("limit"))
        if limit_value and limit_value > 0:
            used_value = _as_float(spend_control.get("used"))
            if used_value is None:
                used_pct = _as_float(spend_control.get("used_percent"))
                remaining_pct = _as_float(spend_control.get("remaining_percent"))
                if used_pct is not None:
                    used_value = limit_value * used_pct / 100
                elif remaining_pct is not None:
                    used_value = limit_value * (100 - remaining_pct) / 100
            if used_value is not None:
                resets_at = _parse_epoch_timestamp(spend_control.get("reset_at"))
                records.append(_record("codex", "credits", used_value, limit_value, resets_at, now))

    return {"status": "ok" if records else "shape-changed", "records": records}


# ---------------------------------------------------------------------------
# Copilot -- ~/.config/github-copilot/{hosts,apps}.json, GET
# api.github.com/copilot_internal/user
# ---------------------------------------------------------------------------


def _copilot_token_from_map(raw: str) -> str | None:
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(parsed, dict) or not parsed:
        return None
    preferred = parsed.get("github.com") or next(iter(parsed.values()), None)
    if not isinstance(preferred, dict):
        return None
    token = preferred.get("oauth_token")
    return token if isinstance(token, str) and token else None


def _copilot_credential() -> str | None:
    for path in (COPILOT_HOSTS_PATH, COPILOT_APPS_PATH):
        raw = _read_credential_file(path)
        if not raw:
            continue
        token = _copilot_token_from_map(raw)
        if token:
            return token
    return None


def probe_copilot() -> dict:
    now = now_epoch()
    token = _copilot_credential()
    if token is None:
        return {"status": "unreachable", "records": []}

    def _fetch(tok: str) -> tuple[int | None, dict | None]:
        headers = dict(COPILOT_HEADERS)
        headers["Authorization"] = f"token {tok}"
        return _http_request("GET", COPILOT_ENDPOINT, headers=headers)

    status, body = _fetch(token)
    if status == 401:
        # An active editor session rotates this token; re-read once before
        # giving up so a race with the plugin's own refresh does not read as
        # a failure.
        reread = _copilot_credential()
        if not reread or reread == token:
            return {"status": "unauthorized", "records": []}
        token = reread
        status, body = _fetch(token)

    if status is None:
        return {"status": "unreachable", "records": []}
    if status == 401:
        return {"status": "unauthorized", "records": []}
    if status != 200 or not isinstance(body, dict):
        return {"status": "shape-changed", "records": []}

    snapshots = body.get("quota_snapshots") or body.get("quotaSnapshots")
    if not isinstance(snapshots, dict):
        return {"status": "shape-changed", "records": []}

    records = []
    premium = snapshots.get("premium_interactions") or snapshots.get("premiumInteractions")
    if isinstance(premium, dict):
        remaining = _as_float(premium.get("percent_remaining"))
        if remaining is None:
            remaining = _as_float(premium.get("percentRemaining"))
        entitlement_zero = premium.get("entitlement") == 0
        unlimited = premium.get("unlimited") is True
        if remaining is not None and not entitlement_zero and not unlimited:
            used = max(0.0, min(100.0, 100.0 - remaining))
            # GitHub's own API gives no reset timestamp for this quota, and
            # Copilot's premium-request allowance is a calendar-month
            # entitlement -- `monthly` is the closest of our four kinds, an
            # assumption rather than something the API states.
            records.append(_record("copilot", "monthly", used, 100.0, None, now))

    return {"status": "ok" if records else "shape-changed", "records": records}


# ---------------------------------------------------------------------------
# Gemini CLI -- ~/.gemini/oauth_creds.json, POST
# cloudcode-pa.googleapis.com/v1internal:{loadCodeAssist,retrieveUserQuota}
# ---------------------------------------------------------------------------


def _gemini_credential() -> dict | None:
    raw = _read_credential_file(GEMINI_CREDENTIAL_PATH)
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    token = parsed.get("access_token")
    if not isinstance(token, str) or not token:
        return None
    return {"access_token": token}


def _gemini_post(path: str, token: str, payload: dict) -> tuple[int | None, dict | None]:
    body = json.dumps(payload).encode("utf-8")
    return _http_request(
        "POST",
        f"{GEMINI_ENDPOINT}:{path}",
        body=body,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        },
    )


def probe_gemini() -> dict:
    now = now_epoch()
    credential = _gemini_credential()
    if credential is None:
        return {"status": "unreachable", "records": []}

    load_payload = {"metadata": {"ideType": "GEMINI_CLI", "pluginType": "GEMINI"}}
    status, body = _gemini_post("loadCodeAssist", credential["access_token"], load_payload)
    if status == 401:
        # The Gemini CLI itself refreshes this file in the background using
        # client credentials this probe is never given; only ever re-read.
        reread = _gemini_credential()
        if not reread or reread["access_token"] == credential["access_token"]:
            return {"status": "unauthorized", "records": []}
        credential = reread
        status, body = _gemini_post("loadCodeAssist", credential["access_token"], load_payload)

    if status is None:
        return {"status": "unreachable", "records": []}
    if status == 401:
        return {"status": "unauthorized", "records": []}
    if status != 200 or not isinstance(body, dict):
        return {"status": "shape-changed", "records": []}

    project = body.get("cloudaicompanionProject")
    quota_payload = {"project": project} if isinstance(project, str) and project else {}

    status, body = _gemini_post("retrieveUserQuota", credential["access_token"], quota_payload)
    if status is None:
        return {"status": "unreachable", "records": []}
    if status == 401:
        return {"status": "unauthorized", "records": []}
    if status != 200 or not isinstance(body, dict):
        return {"status": "shape-changed", "records": []}

    buckets = body.get("buckets")
    if not isinstance(buckets, list):
        return {"status": "shape-changed", "records": []}

    tightest = None
    tightest_used = -1.0
    for bucket in buckets:
        if not isinstance(bucket, dict):
            continue
        remaining = _as_float(bucket.get("remainingFraction"))
        if remaining is None:
            continue
        used = max(0.0, min(100.0, (1.0 - remaining) * 100.0))
        if used > tightest_used:
            tightest_used = used
            tightest = bucket

    if tightest is None:
        return {"status": "shape-changed", "records": []}

    reset_epoch = _parse_iso_timestamp(tightest.get("resetTime"))
    window_seconds = (reset_epoch - now) if reset_epoch else None
    # Reported per model, not per fixed window length; the single tightest
    # bucket stands in for the provider so quota_snapshot keeps one row per
    # (provider, window_kind) rather than inventing a fifth kind for
    # "per-model" -- see docs/local-readers.md for the tradeoff.
    window_kind = _bucket_window_kind(window_seconds)
    records = [_record("gemini", window_kind, tightest_used, 100.0, reset_epoch, now)]
    return {"status": "ok", "records": records}


# ---------------------------------------------------------------------------
# Kimi CLI -- ~/.kimi-code/credentials/kimi-code.json, GET
# api.kimi.com/coding/v1/usages
# ---------------------------------------------------------------------------


def _kimi_token() -> str | None:
    raw = _read_credential_file(KIMI_CREDENTIAL_PATH)
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    token = parsed.get("access_token")
    if not isinstance(token, str) or not token:
        return None
    expires_at = _as_float(parsed.get("expires_at"))
    # 60s skew, matching the Kimi menubar client: a token about to die is
    # already useless, and only the Kimi CLI itself ever refreshes it.
    if expires_at is not None and expires_at <= now_epoch() + 60:
        return None
    return token


def probe_kimi() -> dict:
    now = now_epoch()
    token = _kimi_token()
    if token is None:
        return {"status": "unreachable", "records": []}

    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
        "X-Msh-Platform": "kimi_code_cli",
    }
    status, body = _http_request("GET", KIMI_ENDPOINT, headers=headers)
    if status is None:
        return {"status": "unreachable", "records": []}
    if status in (401, 403):
        # Never self-refresh; a rejected token is terminal until the Kimi
        # CLI itself runs and rotates it, same rule as every other provider.
        return {"status": "unauthorized", "records": []}
    if status != 200 or not isinstance(body, dict):
        return {"status": "shape-changed", "records": []}

    records = []
    usage = body.get("usage")
    if isinstance(usage, dict):
        limit_value = _as_float(usage.get("limit"))
        if limit_value and limit_value > 0:
            used_value = _as_float(usage.get("used"))
            if used_value is None:
                remaining = _as_float(usage.get("remaining"))
                if remaining is not None:
                    used_value = max(0.0, limit_value - remaining)
            if used_value is not None:
                resets_at = _parse_reset(
                    usage.get("resetTime")
                    or usage.get("resetAt")
                    or usage.get("reset_time")
                    or usage.get("reset_at")
                )
                # The top-level usage envelope is the account's weekly quota
                # (its reset lands ~7 days out), matching the Kimi menubar's
                # own label for this field.
                records.append(_record("kimi", "weekly", used_value, limit_value, resets_at, now))

    limits = body.get("limits")
    if isinstance(limits, list):
        for entry in limits:
            if not isinstance(entry, dict):
                continue
            detail = entry.get("detail")
            window = entry.get("window") or {}
            if not isinstance(detail, dict) or not isinstance(window, dict):
                continue
            limit_value = _as_float(detail.get("limit"))
            if not limit_value or limit_value <= 0:
                continue
            used_value = _as_float(detail.get("used"))
            if used_value is None:
                remaining = _as_float(detail.get("remaining"))
                if remaining is not None:
                    used_value = max(0.0, limit_value - remaining)
            if used_value is None:
                continue
            window_seconds = _kimi_window_seconds(window.get("duration"), window.get("timeUnit"))
            resets_at = _parse_reset(
                detail.get("resetTime")
                or detail.get("resetAt")
                or detail.get("reset_time")
                or detail.get("reset_at")
            )
            records.append(
                _record(
                    "kimi",
                    _bucket_window_kind(window_seconds),
                    used_value,
                    limit_value,
                    resets_at,
                    now,
                )
            )

    return {"status": "ok" if records else "shape-changed", "records": records}


# ---------------------------------------------------------------------------
# spool + upload -- deliberately not shared with local_usage.py
# ---------------------------------------------------------------------------
#
# `agent/readers/local_usage.py` has its own spool/flush/post pair, doing the
# same three things (bounded append, drain-and-requeue, POST-with-batching).
# Importing across the two files would couple two programs that ship, are
# scheduled and must independently degrade (`exit 0`) on their own -- exactly
# the reason `local_usage.py` itself ports CodeBurn's ideas rather than
# depending on it. So this is the same ~30 lines, copied rather than shared,
# posting to a different endpoint (`/api/v1/ingest/quota`, not `/v1/logs` or
# `/api/v1/ingest/session-context`) with a different, much smaller record
# shape.


def spool_records(records: list[dict]) -> None:
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        if SPOOL_PATH.exists() and SPOOL_PATH.stat().st_size > SPOOL_MAX_BYTES:
            lines = SPOOL_PATH.read_text().splitlines()
            SPOOL_PATH.write_text("\n".join(lines[len(lines) // 2 :]) + "\n")
        with SPOOL_PATH.open("a") as handle:
            for record in records:
                handle.write(json.dumps(record, separators=(",", ":")) + "\n")
    except OSError:
        pass


def _read_jsonl(path: Path) -> list[dict]:
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        if not line.strip():
            continue
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def post_quota(endpoint: str, token: str, records: list[dict]) -> bool:
    if not records:
        return True
    body = json.dumps({"records": records}).encode("utf-8")
    request = urllib.request.Request(
        endpoint.rstrip("/") + "/api/v1/ingest/quota",
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
            "User-Agent": USER_AGENT,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=UPLOAD_TIMEOUT_S) as response:
            return 200 <= response.status < 300
    except urllib.error.HTTPError as exc:
        # A 4xx will never be accepted on retry; treat it as handled so it
        # does not sit in the spool forever blocking everything behind it.
        return 400 <= exc.code < 500
    except (urllib.error.URLError, OSError, ValueError):
        return False


def flush_spool() -> dict:
    endpoint = os.environ.get(TOKENOMICS_ENDPOINT_ENV)
    token = os.environ.get(TOKENOMICS_TOKEN_ENV)
    summary = {"uploaded": 0, "requeued": 0}
    if not SPOOL_PATH.exists() or not endpoint or not token:
        return summary

    drain_path = STATE_DIR / f"quota-spool.draining.{os.getpid()}.jsonl"
    try:
        SPOOL_PATH.rename(drain_path)
    except OSError:
        return summary
    pending = _read_jsonl(drain_path)
    try:
        drain_path.unlink()
    except OSError:
        pass

    unsent: list[dict] = []
    for start in range(0, len(pending), UPLOAD_BATCH_SIZE):
        batch = pending[start : start + UPLOAD_BATCH_SIZE]
        if post_quota(endpoint, token, batch):
            summary["uploaded"] += len(batch)
        else:
            summary["requeued"] += len(batch)
            unsent.extend(batch)

    if unsent:
        spool_records(unsent)
    return summary


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

_PROBES = {
    "claude": probe_claude,
    "codex": probe_codex,
    "copilot": probe_copilot,
    "gemini": probe_gemini,
    "kimi": probe_kimi,
}


def probe_all() -> dict[str, dict]:
    outcomes = {}
    for provider, probe in _PROBES.items():
        try:
            outcomes[provider] = probe()
        except Exception:
            outcomes[provider] = {"status": "unreachable", "records": []}
    return outcomes


def run_sync(*, dry_run: bool) -> dict:
    outcomes = probe_all()
    summary: dict[str, object] = {}
    all_records: list[dict] = []
    for provider, outcome in outcomes.items():
        summary[provider] = f"{outcome['status']} ({len(outcome['records'])} windows)"
        all_records.extend(outcome["records"])

    if not dry_run:
        if all_records:
            spool_records(all_records)
        flush_summary = flush_spool()
        summary["uploaded"] = flush_summary["uploaded"]
        summary["requeued"] = flush_summary["requeued"]

    return summary


def print_status() -> None:
    outcomes = probe_all()
    print(f"State dir: {STATE_DIR}")
    print(f"Spool: {SPOOL_PATH} ({'exists' if SPOOL_PATH.exists() else 'empty'})")
    print()
    for provider in PROVIDERS:
        outcome = outcomes[provider]
        print(f"{provider:<10} status={outcome['status']:<16} windows={len(outcome['records'])}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Tokenomics live vendor-quota probe")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--sync", action="store_true", help="Probe every provider and upload")
    group.add_argument(
        "--status", action="store_true", help="Probe every provider, print status, no upload"
    )
    group.add_argument(
        "--dry-run", action="store_true", help="Probe every provider and print counts, no upload"
    )
    args = parser.parse_args(argv)

    if args.status or not (args.sync or args.dry_run):
        print_status()
        return 0

    summary = run_sync(dry_run=args.dry_run)
    for key, value in summary.items():
        print(f"{key}: {value}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BaseException:
        # Same rule as local_usage.py and cc_context.py: a scheduled probe
        # that throws is a cron mailbox filling up, not a session breaking,
        # but it must never be a non-zero exit either.
        sys.exit(0)
