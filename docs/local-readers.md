# Local-file readers (Cursor, GitHub Copilot)

Cursor and GitHub Copilot's JetBrains plugin have no client-side OpenTelemetry
exporter you can point at Tokenomics. `agent/readers/local_usage.py` closes that gap by
reading the local files each tool already writes for its own history, and
uploading only the token counts and attribution facts Tokenomics needs — never a
prompt, a reply, or a file path.

This is a deliberately different piece of software from `agent/hooks/cc_context.py`:
the hook runs on every tool call and must never add latency to a session, so it
never opens a database. The reader runs on a schedule (cron/launchd, every 15
minutes is enough) and does the SQLite/JSONL work the hook cannot afford to.

## What it reads

| Source | Path | Stage |
|---|---|---|
| Cursor bubbles | `state.vscdb` → `cursorDiskKV` `bubbleId:%` keys | 5a |
| Cursor agentKv (fallback) | same DB, `agentKv:blob:%` keys | 5a |
| Copilot CLI session store | `~/.copilot/session-store.db` | 5a |
| Copilot VS Code OTel store | `.../github.copilot-chat/agent-traces.db` | 5a |
| Copilot legacy CLI legs | `~/.copilot/session-state/<id>/events.jsonl` | 5b |
| Copilot VS Code chat sessions | `workspaceStorage/<hash>/chatSessions/*.jsonl`, `globalStorage/emptyWindowChatSessions/*.jsonl` | 5b |
| Copilot workspace transcripts | `workspaceStorage/<hash>/GitHub.copilot-chat/transcripts/*.jsonl` | 5b |
| Copilot JetBrains (opt-in `--jetbrains`) | `~/.config/github-copilot/<ide>/<kind>/<storeId>/copilot-*-nitrite.db` | 5c |

Default paths follow each tool's own OS convention (macOS/Linux/Windows); every
path can be overridden — `TOKENOMICS_CURSOR_DB`, `TOKENOMICS_COPILOT_SESSION_STORE_DB`,
`TOKENOMICS_COPILOT_SESSION_STATE_DIR`, `TOKENOMICS_COPILOT_OTEL_DB`,
`TOKENOMICS_COPILOT_JETBRAINS_DIR`, `TOKENOMICS_COPILOT_MANAGED_SETTINGS`,
`TOKENOMICS_COPILOT_CONFIG_JSON` — for a machine with a nonstandard layout, or a
fixture in a test. The last two are read only to detect OTLP-export
precedence (see "Choose one Copilot path" below), never for usage data.

## Privacy (CLAUDE.md invariant 9)

Nothing here collects prompt or code content. Where a store has no real token
count — Cursor's v3 zero-token bubbles, Copilot workspace transcripts, every
JetBrains turn — the reader estimates one from the **character count** of the
text it is standing in for (roughly 4 characters per token, the same rule of
thumb CodeBurn uses), computes that number **locally**, and uploads only the
resulting integer with `tokenomics.tokens_estimated="true"` set on the row. The text
itself is read into memory to be counted and discarded; it is never part of any
request this reader makes. Rows with no true per-event timestamp (Cursor's
agentKv fallback) are stamped with the source file's own modification time and
carry `tokenomics.ts_source="file_mtime"`, so a report can tell an exact time from an
approximate one.

## Safety: never the live database

Cursor and VS Code write their SQLite stores in WAL mode while you are actively
using them. The reader never opens the live file: it copies the database (and
its `-wal`/`-shm` siblings, when present) into a temporary directory and opens
that copy read-only. A crash or a lock contention on the copy can never corrupt
or stall the application you are using.

## Precedence and dedup

Six Copilot sources can describe overlapping activity; the rules that keep a
session's usage counted once, ported from CodeBurn:

- **OTel over chat sessions.** If `agent-traces.db` exists, VS Code's
  `chatSessions`/`emptyWindowChatSessions` journals are not read at all for
  that machine — the OTel store carries the same turns with full
  input/output/cache token counts, where the journal has output only.
- **Transcripts skip any hash with a chat-session file.** A workspace whose
  `chatSessions/` directory has at least one file is the modern, token-bearing
  source for that workspace; its legacy `GitHub.copilot-chat/transcripts/`
  directory is not also read.
- **Session-store rows over shutdown rollups, per (session, model).** The CLI's
  `session-store.db` records one row per API request as it happens; the
  `events.jsonl` `session.shutdown` event is a per-model rollup written only on
  a clean exit and is cumulative across every resume leg. Where store rows
  exist, the reader trusts them for input/cache tokens and derives only the
  **uncached remainder** the store's `input_tokens` column already includes
  cache reads and writes in. Where a leg's rollup total exceeds what its rows
  cover, the excess is emitted once as a residual, never as a second full copy.
- **A resumed session's rollup is a running total, not a delta.** Each
  `session.shutdown` in one `events.jsonl` carries the *cumulative* usage since
  the session started; the reader subtracts the previous leg's cumulative
  total to get that leg's own usage. A successful in-session compaction resets
  those counters, so a compaction anchors the next leg's interval instead of
  the previous leg. A leg reporting *less* than its predecessor is treated as a
  fresh accounting epoch, not a negative delta.
- **A 24-hour quiet window.** A CLI session is not uploaded until its
  `events.jsonl` has gone a full day without a new line. Reconciliation between
  the store and the rollup is only ever complete once every row has landed; a
  shrunk residual could never retract a larger value already sent.

Every row's dedup key becomes its `request_id` attribute, which is what the
receiver's `_stable_event_uid` hashes into ClickHouse's idempotency key
(migration 0025's `ReplacingMergeTree`) — re-running a sync against the same
data is always safe, never a duplicate:

| Source | Dedup key |
|---|---|
| Cursor bubble | `cursor:bubble:<bubbleId row key>` |
| Cursor agentKv | `cursor:agentKv:<requestId>` |
| Copilot session-store | `copilot-store:<sessionId>:<rowId>:<hash of created_at+tokens+model>` |
| Copilot OTel span | `copilot-otel:<spanId>` |
| Copilot shutdown rollup | `copilot:<sessionId>:shutdown:<model>:<leg>` |
| Copilot shutdown residual | `copilot:<sessionId>:shutdown-residual:<model>:<leg>` |
| Copilot assistant turn | `copilot:<sessionId>:<messageId>` |
| Copilot chat session | `copilot-chatsession:<sessionId>:<requestId>` |
| Copilot transcript | `copilot:<sessionId>:<messageId>` |
| Copilot JetBrains turn | `copilot:jb:<conversationId>:<turnIndex>` |

## Choose one Copilot path

Copilot has two ways into Tokenomics: its own first-party OTLP export (the
"managed-settings", "shell" and "vscode-settings" snippets on the Copilot
onboarding page) and this reader. Both describe the same API request, but
each stamps it with a different `request_id` -- OTLP from a span id, the
reader from a store-row hash -- so ClickHouse's `ReplacingMergeTree` cannot
collapse them into one row. A tenant that turns on both paths double-counts
every dollar of Copilot spend, silently, because both uploads succeed.

CodeBurn's answer to *intra-source* overlap (OTel over chat sessions, chat
sessions over transcripts -- see "Precedence and dedup" above) is that a
richer source disables a weaker one entirely rather than trying to dedupe
across stores after the fact. This reader ports the same stance to the
OTLP-vs-reader boundary: **before scanning any Copilot source**, it checks
whether OTLP export is already configured on this machine, by reading the
same files the onboarding snippets tell a developer or admin to write:

| Onboarding snippet | File checked | Keys checked |
|---|---|---|
| `managed-settings` | `~/.copilot/managed-settings.json` (override `TOKENOMICS_COPILOT_MANAGED_SETTINGS`) | `telemetry.enabled == true` and `telemetry.endpoint` non-empty |
| `shell` (env) | the reader's own process environment | `COPILOT_OTEL_ENABLED` truthy and `OTEL_EXPORTER_OTLP_ENDPOINT` set. A cron sync does not inherit a login profile, so a shell-only setup on a cron cadence is NOT auto-detected -- avoid combining the shell snippet with the reader |
| `shell` | `~/.copilot/config.json` (override `TOKENOMICS_COPILOT_CONFIG_JSON`) | `otel.enabled` + `otel.endpoint`, or the literal `COPILOT_OTEL_ENABLED` + `OTEL_EXPORTER_OTLP_ENDPOINT` keys |
| `vscode-settings` | VS Code's `User/settings.json`, next to `TOKENOMICS_COPILOT_VSCODE_HOME`'s `globalStorage` | `github.copilot.chat.otel.enabled == true` and `github.copilot.chat.otel.otlpEndpoint` non-empty |

If any of these is configured, every Copilot source -- session-store, OTel,
`events.jsonl`, chat sessions, transcripts, JetBrains -- is skipped, and
`--status`/`--dry-run` report each one as `skipped (OTLP export active --
avoiding double count)` rather than going quiet about it: a source that was
never scanned is a fact worth a row, not a silent absence. Cursor has no
OTLP path of its own and is never affected.

This check is client-side and file-based on purpose -- CLAUDE.md's "we never
guess" rules out a server-side fuzzy match between an OTLP span and a reader
row, so precedence has to be decided before either upload happens, using
only what a developer's own machine can tell it. The check never reads a
`headers`/`Authorization`/token value from any of these files, only the
enabled/endpoint keys above.

`--copilot-anyway` scans every Copilot source regardless, printing a warning
that names exactly what it is overriding. It exists for the diagnostic case
-- confirming what the reader *would* see -- and will double-count Copilot
spend for real if both paths are actually reaching Tokenomics at the same time.

## Provider inference

Model name and, for Copilot, the tool-call id prefix, decide the `provider`
attribute the price book keys on:

| Signal | Provider |
|---|---|
| `claude-*` model | `anthropic` |
| `gpt-*`, `o1*`, `o3*` model | `openai` |
| `gemini-*` model | `google` |
| Copilot tool-call id `call_` | `openai` |
| Copilot tool-call id `toolu_`, `tooluse_` | `anthropic` |
| Copilot tool-call id `toolu_bdrk_` | `bedrock` |
| Copilot tool-call id `toolu_vrtx_` | `vertex` |

Nothing inferable is sent as `""`, which the pricing engine reports as
unpriced rather than silently mispricing it as the wrong vendor.

## Repository attribution

A store that names a real repository (Copilot's `sessions.repository` column,
or a `github.copilot.git.repository` OTel attribute) has that value posted as a
`repo_remote` field on a `SessionStart`-shaped record to the same
`/api/v1/ingest/session-context` endpoint the hook uses — normalised
server-side with `vcs.matching.normalize_repo_key`, the same function every
other repo-linking path in this codebase uses, so it joins to the same
repository row a webhook would report. Attribution then rides the same ASOF
timeline join every other tool's does (invariant 7); no fact row carries a repo
column of its own.

Cursor's workspace mapping is a local folder path, not a git remote, so Cursor
rows are not attributed to a repository in v1 — they land under
`__unallocated__`, honestly, rather than guessing. Run the Cursor Admin API
connector alongside this reader if per-repo Cursor spend matters.

## Running it

```bash
python3 agent/readers/local_usage.py --status              # what would be read, no upload
python3 agent/readers/local_usage.py --dry-run              # parse and print, no upload, no watermark advance
python3 agent/readers/local_usage.py --sync                 # read, upload, advance watermarks
python3 agent/readers/local_usage.py --sync --jetbrains      # also scan JetBrains IDE stores
python3 agent/readers/local_usage.py --status --copilot-anyway  # diagnostic: ignore OTLP precedence
```

`TOKENOMICS_ENDPOINT` and `TOKENOMICS_TOKEN` (the same ingest key the hook uses) must be set
in the environment for `--sync` to upload anything; `--status` and `--dry-run`
work without them. State lives under `TOKENOMICS_STATE_DIR` (default
`~/.claude/tokenomics`, shared with the hook): `reader-spool.jsonl` for records
awaiting upload, and `readers/<source>.json` for each source's watermark.

Like the hook, the reader is stdlib-only, bounds every file and network
operation, and always exits 0 — a scheduled task that fails loudly is a
developer's cron mailbox filling up, not a session breaking, but silent success
that quietly stopped working is worse than either, which is exactly what
`--status` is for.

## Quota probe (`agent/readers/quota_probe.py`)

A different reader, for a different gap. `local_usage.py` above reconstructs
*spend* Cursor and Copilot never export over OTLP. `quota_probe.py` reads a
number none of these tools export at all, from any channel: how close the
account is to its vendor-side rate limit. Claude Code's own metrics say what
one request cost; nothing says how much of the account's 5-hour or weekly
cap is left. Five tools — Claude Code, Codex, GitHub Copilot, Gemini CLI and
Kimi CLI — each keep their own OAuth login on the developer's machine, and
each vendor exposes an undocumented HTTP endpoint that answers exactly that
question for that login. This reader calls it, on the same cron/launchd
schedule as `local_usage.py` (every 15-30 minutes is enough — quota moves
slowly compared to spend), and uploads only the resulting numbers.

| Provider | Credential source | Usage endpoint |
|---|---|---|
| Claude Code | `~/.claude/.credentials.json`, or the macOS Keychain item `Claude Code-credentials` | `GET api.anthropic.com/api/oauth/usage` |
| Codex | `~/.codex/auth.json` (only when `auth_mode` is `chatgpt`) | `GET chatgpt.com/backend-api/wham/usage` |
| GitHub Copilot | `~/.config/github-copilot/hosts.json`, falling back to `apps.json` | `GET api.github.com/copilot_internal/user` |
| Gemini CLI | `~/.gemini/oauth_creds.json` | `POST cloudcode-pa.googleapis.com/v1internal:{loadCodeAssist,retrieveUserQuota}` |
| Kimi CLI | `~/.kimi-code/credentials/kimi-code.json` | `GET api.kimi.com/coding/v1/usages` |

Every one of these is an undocumented, internal API a vendor could change or
remove without notice. `--status` reports one of `ok`, `unreachable`,
`unauthorized` or `shape-changed` per provider rather than failing silently,
and nothing else in a rollout depends on this working — see the honest note
on the "quota probe" onboarding step.

**Never spend a single-use refresh token.** Codex's `refresh_token` is
consumed the instant it is used; a probe that called the refresh endpoint on
its own schedule could invalidate the session the developer is actually
using Codex in. So this file never calls a vendor's token-refresh endpoint,
for any provider, under any circumstance. On a 401 it re-reads the
credential source once — on the chance the owning CLI already rotated it in
the background — and reports `unauthorized` if the token did not change.

### Privacy

What is read: a used amount, a limit, and a reset time, per (provider,
window). Nothing else in the response body is ever parsed, printed, spooled
or uploaded.

What is sent: `{provider, window_kind, used, limit, resets_at, captured_at,
source: "live"}` to `POST /api/v1/ingest/quota`, on the same fleet-wide
ingest key `local_usage.py` and the git-context hook already use.

What never leaves the machine: the credential itself. No access token,
refresh token, ID token, or account/device identifier is ever placed in a
record, written to the spool file, or printed by `--status`/`--dry-run` —
every error message that could otherwise embed a bearer token is sanitised
before it reaches stdout. There is also no per-developer identity on the
wire beyond what the shared ingest key already implies (CLAUDE.md invariant
1): `quota_snapshot` carries no `developer_id` column, so with several
developers running the probe under one key, the read side reports whichever
laptop synced most recently per (provider, window_kind) — a deliberately
coarse "how close is *someone* on this team to the cap" signal, not a
per-seat breakdown. See `clickhouse/migrations/0029_quota_snapshot.sql` for
the full reasoning.

### Running it

```bash
python3 agent/readers/quota_probe.py --status    # probe every provider, print status, no upload
python3 agent/readers/quota_probe.py --dry-run    # probe every provider, print counts, no upload
python3 agent/readers/quota_probe.py --sync       # probe every provider, upload
```

Same `TOKENOMICS_ENDPOINT`/`TOKENOMICS_TOKEN` environment as `local_usage.py`, same
`TOKENOMICS_STATE_DIR` convention (its own `quota-spool.jsonl`, not shared with the
other reader's spool file — see the file's own module docstring for why the
two are not one program).

## Credit

The store locations, precedence rules, dedup-key shapes and reconciliation
arithmetic in `local_usage.py` are ported from
[CodeBurn](https://github.com/getcodeburn/codeburn) (MIT). `quota_probe.py`
separately ports which vendor endpoint each tool exposes, which file or
Keychain item each tool's own login writes its credential to, the Keychain
hex-encoding quirk, and the pace-projection guards in `backend/quota/pace.py`.
See `LICENSING.md`'s Third-party licences section for the full notice on
both readers. Nothing here reuses CodeBurn's cost model — cost is always
derived server-side from Tokenomics's own dated price book (invariant 5), and
neither reader ever computes or uploads a dollar figure.
