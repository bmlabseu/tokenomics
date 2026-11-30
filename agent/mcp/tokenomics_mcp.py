#!/usr/bin/env python3
"""Tokenomics spend, over stdio MCP, for a coding agent to ask mid-session.

A developer registers this with their coding agent (Claude Code, Cursor, ...) so the
agent itself can answer "what has this repo cost this month" without a human going to
the dashboard. It is a thin, read-only client of Tokenomics's own HTTP API -- it holds no
credentials of its own beyond a read API key (`accounts.models.ReadApiKey`, `al_read_`
prefix) issued by an org owner/admin from Settings, and it never talks to Postgres or
ClickHouse directly.

Protocol: minimal MCP over stdio, JSON-RPC 2.0, newline-delimited JSON (NOT
Content-Length framed -- that is LSP's convention, not MCP's; the reference
`@modelcontextprotocol/sdk` `StdioServerTransport` this was ported the idea from writes
one JSON object per line both ways, and this file matches that on the wire). Two tools:
`get_usage` and `get_recommendations`. See NOTICE-equivalent credit in LICENSING.md's
CodeBurn section -- the "pseudonymise identity by default, two-tool stdio server"
shape is ported from CodeBurn's `src/mcp/{server.ts,redact.ts}` (MIT), idea only, no
code copied; the redaction target is different in a way explained below.

Rule 10 (`agent/hooks/cc_context.py`'s docstring) applies here too, adapted for a
long-running process rather than a one-shot hook: a malformed frame, a network error, a
401 from Tokenomics -- none of it may crash this process or corrupt the JSON-RPC stream. Every
external call is bounded; every error becomes a clean JSON-RPC error or a tool result
with `isError: true`, logged to stderr, never to stdout (stdout is the wire).

Stdlib only, deliberately -- see CLAUDE.md: "The hook may have none at all [dependencies]
... Do not add a dependency without a reason you would defend in review." A developer's
coding-agent config should not need a virtualenv to run this.

Env vars (all required to actually call Tokenomics; `tools/list` works without any of them so
a client can still discover the tools before a key is configured):
  TOKENOMICS_READ_KEY   The raw `al_read_...` key from Settings -> API keys.
  TOKENOMICS_ENDPOINT   Base URL, e.g. https://tokenomics.example.com (no trailing path).
  TOKENOMICS_ORG        The tenant slug -- the same `<slug>` in `/api/v1/orgs/<slug>/...`.
  TOKENOMICS_STATE_DIR  Where the pseudonymisation salt is cached. Defaults to
                  ~/.claude/tokenomics, the same directory `cc_context.py` already uses.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

VERSION = "0.1.0"
PROTOCOL_VERSION = "2025-06-18"
SERVER_NAME = "tokenomics"

# Bounded so a wedged or malicious Tokenomics endpoint cannot hang this process
# indefinitely (rule 10's "bounded on every external call", generalised from
# the hook to this long-running server).
API_TIMEOUT_S = 15.0
# Analytics list endpoints are already capped server-side (repository_summary's
# `limit=500`, developer_summary's `limit=200`); this is a second, independent
# ceiling so a misbehaving proxy in between cannot hand this process an
# unbounded body.
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_ERROR_BODY_BYTES = 4096

STATE_DIR = Path(os.environ.get("TOKENOMICS_STATE_DIR") or (Path.home() / ".claude" / "tokenomics"))
SALT_PATH = STATE_DIR / "mcp-salt"

INSTRUCTIONS = (
    "Tokenomics measures AI coding agent spend, attributed to developer, repository and pull "
    "request. Use get_usage for spend/usage totals and breakdowns; use "
    "get_recommendations for open cost-reduction findings. Every numeric field is an "
    "envelope ({value, unit, attribution, estimated, suppressed}) -- a null value with "
    "suppressed: true means the organisation's privacy policy or this key's own role "
    "withholds that figure, not that nothing happened; report it as withheld, not zero. "
    "Developer emails and ids are pseudonymised as dev-<hash> unless include_identities "
    "is set. Repository names are never pseudonymised."
)

TOOLS: list[dict[str, Any]] = [
    {
        "name": "get_usage",
        "description": (
            "Tokenomics spend and usage for this organisation over a date range. Omit "
            "group_by for the org-wide headline (coverage, spend, tokens, team "
            "rollups). Set group_by='model' for a per-model daily time series, "
            "'repo' for per-repository totals, or 'developer' for per-developer "
            "totals. A read API key authenticates as the organisation's "
            "lowest-privilege role, so per-developer rows may come back "
            "suppressed even when other roles can see them -- that is the "
            "product's own privacy floor, not a bug in this tool."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "start": {
                    "type": "string",
                    "description": (
                        "ISO date (YYYY-MM-DD), inclusive. Defaults to 30 days before end."
                    ),
                },
                "end": {
                    "type": "string",
                    "description": "ISO date (YYYY-MM-DD), inclusive. Defaults to today.",
                },
                "group_by": {
                    "type": "string",
                    "enum": ["model", "repo", "developer"],
                    "description": "Breakdown dimension. Omit for the org-wide headline.",
                },
                "include_identities": {
                    "type": "boolean",
                    "default": False,
                    "description": "Disable pseudonymisation of developer emails/ids.",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_recommendations",
        "description": (
            "Open cost-reduction recommendations for this organisation (model "
            "routing, idle seats, and similar), with a measured-vs-estimated "
            "summary count. Dismissed recommendations are excluded, matching the "
            "dashboard's own default view."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "include_identities": {
                    "type": "boolean",
                    "default": False,
                    "description": (
                        "No-op today: recommendations are scoped to org, team, "
                        "repo, model or seat subjects, never to an individual "
                        "developer (recommendations.models.Recommendation."
                        "SubjectKind has no 'developer' member). Kept for "
                        "symmetry with get_usage and as a forward-compatible seam."
                    ),
                },
            },
            "additionalProperties": False,
        },
    },
]


class ConfigError(Exception):
    """A required env var is missing or empty. Always caught -- becomes a clean
    tool error, never a crash."""


class ApiError(Exception):
    """Tokenomics's HTTP API returned something a tool call cannot use. Always caught --
    becomes a clean tool error (`isError: true`), never a crash or a JSON-RPC error,
    because the protocol exchange itself succeeded; it is the domain call that failed."""


class Config:
    __slots__ = ("endpoint", "org", "read_key")

    def __init__(self, read_key: str, endpoint: str, org: str) -> None:
        self.read_key = read_key
        self.endpoint = endpoint
        self.org = org


def load_config() -> Config:
    read_key = os.environ.get("TOKENOMICS_READ_KEY", "").strip()
    endpoint = os.environ.get("TOKENOMICS_ENDPOINT", "").strip()
    org = os.environ.get("TOKENOMICS_ORG", "").strip()
    candidates = (
        ("TOKENOMICS_READ_KEY", read_key),
        ("TOKENOMICS_ENDPOINT", endpoint),
        ("TOKENOMICS_ORG", org),
    )
    missing = [name for name, value in candidates if not value]
    if missing:
        raise ConfigError(
            "Missing required env var(s): "
            + ", ".join(missing)
            + ". Register this server with TOKENOMICS_READ_KEY (Settings -> API keys), "
            "TOKENOMICS_ENDPOINT (your Tokenomics base URL) and TOKENOMICS_ORG (the org slug)."
        )
    return Config(read_key=read_key, endpoint=endpoint, org=org)


# ---------------------------------------------------------------------------
# Tokenomics HTTP client -- one read-only GET, bounded, against
# /api/v1/orgs/<org>/... . See accounts/authentication.py: ReadApiKeyAuthentication
# expects `Authorization: Bearer al_read_...` and resolves the tenant from the key
# itself, never from a URL or body parameter -- TOKENOMICS_ORG only has to name the org
# whose slug appears in the path; a key scoped to a different tenant gets a clean
# 404 from HasTenantAccess, not a 403 (CLAUDE.md invariant 3), which is surfaced
# below as a 404 ApiError.
# ---------------------------------------------------------------------------


def api_get(cfg: Config, path: str, params: dict[str, str] | None = None) -> Any:
    org_segment = urllib.parse.quote(cfg.org, safe="")
    url = f"{cfg.endpoint.rstrip('/')}/api/v1/orgs/{org_segment}/{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)

    # TOKENOMICS_ENDPOINT is an operator-configured value (like `endpoint` in
    # agent/hooks/cc_context.py's `_post`), never attacker-supplied input.
    request = urllib.request.Request(  # noqa: S310
        url,
        headers={
            "Authorization": f"Bearer {cfg.read_key}",
            "Accept": "application/json",
            "User-Agent": f"tokenomics-mcp/{VERSION}",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=API_TIMEOUT_S) as response:  # noqa: S310
            body = response.read(MAX_RESPONSE_BYTES)
    except urllib.error.HTTPError as exc:
        detail = exc.read(MAX_ERROR_BODY_BYTES).decode("utf-8", "replace")
        if exc.code == 401:
            raise ApiError(
                "Tokenomics rejected the read API key (401 Unauthorized) -- it may be "
                "revoked or expired. Check TOKENOMICS_READ_KEY."
            ) from exc
        if exc.code == 404:
            raise ApiError(
                f"Tokenomics returned 404 for org {cfg.org!r} at {path!r} -- check "
                "TOKENOMICS_ORG, and that the key is scoped to this organisation "
                "(CLAUDE.md invariant 3: a foreign tenant gets 404, not 403)."
            ) from exc
        raise ApiError(f"Tokenomics returned HTTP {exc.code} for {path!r}: {detail[:500]}") from exc
    except TimeoutError as exc:
        raise ApiError(
            f"Tokenomics did not respond within {API_TIMEOUT_S:.0f}s at {path!r}."
        ) from exc
    except urllib.error.URLError as exc:
        raise ApiError(f"Could not reach Tokenomics at {cfg.endpoint!r}: {exc.reason}") from exc

    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ApiError(f"Tokenomics's response for {path!r} was not valid JSON: {exc}") from exc


# ---------------------------------------------------------------------------
# Pseudonymisation -- ported idea from CodeBurn's redact.ts (see LICENSING.md),
# with a deliberate divergence from it: CodeBurn pseudonymises *project* names
# because its data is entirely local to one machine and one person, so a project
# name is the only thing that could identify anyone else. Tokenomics's data is
# multi-developer and multi-tenant, so the axis that needs pseudonymising is the
# opposite one -- *developer* identity (email, developer_id), never repository
# names, because an agent asking "what has this repo cost" needs the real repo
# name to be a useful answer at all, and a repo is not personal data
# (docs/subject-model.md: "Personal data: Yes" is a person-subject property only).
#
# Walked generically by field name across whatever shape a given endpoint
# returns, rather than one redactor per response shape (CodeBurn's tables.ts/
# redact.ts pair one to a fixed payload) -- get_usage fans out to four different
# endpoints (overview, cost-over-time, repositories, developers), and a
# shape-specific redactor would have to be kept in lockstep with all four.
# ---------------------------------------------------------------------------

_IDENTITY_KEYS = ("developer_id", "user_email")


def _load_salt() -> str:
    try:
        existing = SALT_PATH.read_text(encoding="utf-8").strip()
        if existing:
            return existing
    except OSError:
        pass  # first run, or an unreadable state dir -- fall through and mint one

    salt = secrets.token_hex(32)
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        SALT_PATH.write_text(salt + "\n", encoding="utf-8")
        SALT_PATH.chmod(0o600)
    except OSError:
        pass  # best-effort persistence -- an unpersisted salt still pseudonymises
        # consistently within this one process, just not across restarts.
    return salt


def _pseudonym(value: str, salt: str, org: str) -> str:
    # Bound to `org` as well as `salt`: two different tenants sharing one
    # developer machine (and therefore one salt file) must not be able to
    # correlate a pseudonym across organisations they should not be able to
    # link, e.g. a contractor who holds read keys for two unrelated clients.
    digest = hashlib.sha256(f"{salt}:{org}:{value}".encode()).hexdigest()
    return f"dev-{digest[:6]}"


def redact(node: Any, salt: str, org: str) -> Any:
    if isinstance(node, list):
        return [redact(item, salt, org) for item in node]
    if not isinstance(node, dict):
        return node

    # A developer-shaped row (DeveloperRowSerializer / RepositoryContributorSerializer:
    # developer_id + user_email together) gets one pseudonym derived from whichever
    # identity field is present, applied to both, so the two stay consistent with
    # each other inside this one response.
    source = None
    for key in _IDENTITY_KEYS:
        candidate = node.get(key)
        if candidate:
            source = str(candidate)
            break
    pseudo = _pseudonym(source, salt, org) if source is not None else None

    out: dict[str, Any] = {}
    for key, value in node.items():
        if pseudo is not None and key in _IDENTITY_KEYS:
            out[key] = pseudo
        elif pseudo is not None and key == "avatar_url" and value:
            # A face photo identifies exactly as much as the email it came from.
            out[key] = ""
        elif key == "subject_key" and node.get("subject_kind") == "developer" and value:
            # Forward-compatible: today's SubjectKind choices (org/team/repo/model/
            # seat) never include "developer" (see subject-model.md -- identity
            # resolution is a person-side-only concept and recommendations are
            # agent/repo/org scoped), but redacting by contract rather than by
            # today's enum values means this does not silently start leaking an
            # identity if a future subject kind adds one.
            out[key] = _pseudonym(str(value), salt, org)
        elif key == "self_developer_id" and value:
            out[key] = _pseudonym(str(value), salt, org)
        else:
            out[key] = redact(value, salt, org)

    # spend-flow's node shape (id="developer:<key>", kind="developer", label=email) --
    # not reached by either tool today (get_usage never calls /spend-flow; see
    # docs/mcp.md), handled anyway so this function is safe to reuse if a future
    # tool does.
    if out.get("kind") == "developer":
        if out.get("label"):
            out["label"] = _pseudonym(str(out["label"]), salt, org)
        node_id = out.get("id")
        if isinstance(node_id, str) and node_id.startswith("developer:"):
            out["id"] = "developer:" + _pseudonym(node_id[len("developer:") :], salt, org)

    return out


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

_GROUP_BY_ROUTE = {
    None: ("overview", {}),
    "model": ("cost-over-time", {"group_by": "model"}),
    "repo": ("repositories", {}),
    "developer": ("developers", {}),
}


def _text_result(data: Any) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": json.dumps(data, indent=2)}]}


def _error_result(message: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": message}], "isError": True}


def call_get_usage(args: dict[str, Any]) -> dict[str, Any]:
    group_by = args.get("group_by")
    if group_by is not None and group_by not in ("model", "repo", "developer"):
        return _error_result(
            f"group_by must be one of 'model', 'repo', 'developer' (got {group_by!r})."
        )

    try:
        cfg = load_config()
    except ConfigError as exc:
        return _error_result(str(exc))

    path, extra_params = _GROUP_BY_ROUTE[group_by]
    params = dict(extra_params)
    for key in ("start", "end"):
        value = args.get(key)
        if value:
            params[key] = str(value)

    try:
        data = api_get(cfg, path, params)
    except ApiError as exc:
        return _error_result(str(exc))

    if not args.get("include_identities"):
        data = redact(data, _load_salt(), cfg.org)
    return _text_result(data)


def call_get_recommendations(args: dict[str, Any]) -> dict[str, Any]:
    try:
        cfg = load_config()
    except ConfigError as exc:
        return _error_result(str(exc))

    try:
        # Trailing slash required: mounted as
        # `api/v1/orgs/<slug>/recommendations/` + the empty-string path in
        # recommendations/urls.py, i.e. the slash is the whole final segment.
        data = api_get(cfg, "recommendations/")
    except ApiError as exc:
        return _error_result(str(exc))

    if not args.get("include_identities"):
        data = redact(data, _load_salt(), cfg.org)
    return _text_result(data)


_TOOL_HANDLERS = {
    "get_usage": call_get_usage,
    "get_recommendations": call_get_recommendations,
}


# ---------------------------------------------------------------------------
# JSON-RPC 2.0 over newline-delimited stdio
# ---------------------------------------------------------------------------


def _rpc_result(id_: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": id_, "result": result}


def _rpc_error(id_: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message}}


def _handle_initialize(id_: Any) -> dict[str, Any]:
    return _rpc_result(
        id_,
        {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": SERVER_NAME, "version": VERSION},
            "instructions": INSTRUCTIONS,
        },
    )


def _handle_tools_call(id_: Any, params: Any) -> dict[str, Any]:
    if not isinstance(params, dict):
        return _rpc_error(id_, -32602, "tools/call requires a params object.")
    name = params.get("name")
    handler = _TOOL_HANDLERS.get(name)
    if handler is None:
        return _rpc_error(id_, -32602, f"Unknown tool: {name!r}")
    arguments = params.get("arguments")
    if not isinstance(arguments, dict):
        arguments = {}
    try:
        result = handler(arguments)
    except Exception as exc:  # a tool bug must not take the whole server down
        # (rule 10, adapted): report it as a failed call, not a crash.
        print(f"tokenomics-mcp: tool {name!r} raised: {exc!r}", file=sys.stderr)
        result = _error_result(f"Internal error running {name!r}: {exc}")
    return _rpc_result(id_, result)


def dispatch(message: Any) -> dict[str, Any] | None:
    """Returns the JSON-RPC response to send, or None for a notification (no
    response) or a malformed/unaddressable frame that cannot be answered."""
    if not isinstance(message, dict):
        return None

    method = message.get("method")
    has_id = "id" in message
    id_ = message.get("id")

    if method == "initialize":
        return _handle_initialize(id_)
    if method == "notifications/initialized":
        return None  # a notification: MCP does not want a response to this
    if method == "tools/list":
        return _rpc_result(id_, {"tools": TOOLS})
    if method == "tools/call":
        return _handle_tools_call(id_, message.get("params"))

    if not has_id:
        return None  # an unrecognised notification -- nothing to answer
    return _rpc_error(id_, -32601, f"Method not found: {method!r}")


def _send(message: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def main() -> None:
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue

        try:
            message = json.loads(line)
        except ValueError as exc:
            # No id could be trusted here -- the frame itself failed to parse --
            # so this is JSON-RPC's own "id: null" convention for a parse error,
            # not a guess at what the caller meant. Logged to stderr, never
            # stdout: stdout is the wire, and one corrupted line must not corrupt
            # every message after it (rule 10's "never crash a session", applied
            # to the transport rather than the tool calls).
            print(f"tokenomics-mcp: malformed JSON-RPC frame ignored: {exc}", file=sys.stderr)
            _send(_rpc_error(None, -32700, "Parse error"))
            continue

        try:
            response = dispatch(message)
        except Exception as exc:  # see main() docstring: this process must keep
            # serving even when a frame we did not anticipate breaks our own
            # dispatch logic.
            print(f"tokenomics-mcp: unexpected error handling frame: {exc!r}", file=sys.stderr)
            id_ = message.get("id") if isinstance(message, dict) else None
            response = _rpc_error(id_, -32603, "Internal error") if id_ is not None else None

        if response is not None:
            _send(response)

    # stdin closed (the client exited, or piped EOF): a clean shutdown, not a
    # failure -- exit 0 unconditionally, same contract as cc_context.py's hook.


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    sys.exit(0)
