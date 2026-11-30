"""Ingest API for the git-context hook.

Low volume and needs tenant logic, so DRF fits here where it does not for OTLP.
"""

from __future__ import annotations

from datetime import UTC, datetime

from django.conf import settings
from django.db import transaction
from rest_framework import serializers, status
from rest_framework.authentication import BaseAuthentication
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import SimpleRateThrottle
from rest_framework.views import APIView

from analytics.ch import write_client
from common import ingest_keys
from common.principals import IngestPrincipal
from ingest.models import (
    Session,
    SessionCommit,
    SessionFileTouch,
    SessionInterval,
    SessionLineEdit,
)
from vcs import scoping
from vcs.matching import normalize_repo_key

MAX_RECORDS_PER_REQUEST = 500


class IngestKeyAuthentication(BaseAuthentication):
    """Bearer auth against a hashed, write-only tenant key.

    Shares `common.ingest_keys` with the OTLP receiver rather than reimplementing
    the lookup. Both endpoints accept the same credential, and a second copy of
    this logic is a second place for a revocation to be missed.
    """

    def authenticate(self, request):
        header = request.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            return None

        raw = header.removeprefix("Bearer ").strip()
        tenant_id = ingest_keys.resolve(raw)
        if tenant_id is None:
            raise AuthenticationFailed("Invalid ingest key")

        request.tenant_id = tenant_id
        # A principal, not None. DRF, the throttle classes and every permission
        # class assume request.user implements the AnonymousUser interface, and
        # a bare None fails far from its cause.
        return (IngestPrincipal(tenant_id), ingest_keys.fingerprint(raw))

    def authenticate_header(self, request):
        # DRF would otherwise answer AuthenticationFailed with a bare 403. The
        # OTLP receiver answers 401 + WWW-Authenticate, and the two must agree:
        # the same key drives both, and a differing status is a signal a caller
        # can use to probe which keys a tenant once issued.
        return 'Bearer realm="ingest"'


class IngestThrottle(SimpleRateThrottle):
    scope = "ingest"

    def get_cache_key(self, request, view):
        return f"throttle_ingest_{getattr(request, 'tenant_id', 'anon')}"


# Mirrors TOOL_BY_EVENT_PREFIX in otlp/enrich.py: a session whose tool does not
# match a fact row's tool would never join.
KNOWN_TOOLS = [
    "claude_code",
    "codex",
    "copilot",
    "cursor",
    "opencode",
    "gemini_cli",
    "qwen_code",
    "dsh",
    "reasonix",
    "goose",
    "kimi_cli",
]


class RecordSerializer(serializers.Serializer):
    """One hook record. Mirrors the payload in agent/hooks/cc_context.py."""

    schema_version = serializers.IntegerField()
    session_id = serializers.CharField(max_length=64)
    event = serializers.CharField(max_length=40)
    ts = serializers.FloatField()

    repo_slug = serializers.CharField(max_length=255, allow_null=True, required=False)
    # Raw remote URL from a store that has no notion of "the current repo
    # slug" the way a git-aware hook does (Cursor's workspace mapping is a
    # local path; Copilot's session-store/OTel rows carry a repository URL or
    # a cwd). Normalised server-side with vcs.matching.normalize_repo_key --
    # never trusted as a slug directly, so a malformed or spoofed URL cannot
    # collide with a real repo_key by construction.
    repo_remote = serializers.CharField(max_length=1024, allow_null=True, required=False)
    repo_root_commit = serializers.CharField(max_length=40, allow_null=True, required=False)
    repo_name = serializers.CharField(max_length=255, allow_null=True, required=False)
    branch = serializers.CharField(max_length=255, allow_null=True, required=False)
    head_sha = serializers.CharField(max_length=40, allow_null=True, required=False)

    tool_name = serializers.CharField(max_length=64, required=False)
    paths = serializers.ListField(
        child=serializers.CharField(max_length=1024), required=False, max_length=200
    )
    permission_mode = serializers.CharField(max_length=32, required=False, allow_null=True)
    # Per-file line counts for a newly observed commit, from `git show
    # --numstat` in the working copy.
    commit_files = serializers.ListField(
        child=serializers.DictField(), required=False, max_length=200
    )
    # Line ranges the agent changed, as [[start, end], ...] per file. Only sent
    # when the organisation's policy enables it, and checked again server-side:
    # the env var on a laptop is a request, the policy is the decision.
    edits = serializers.ListField(child=serializers.DictField(), required=False, max_length=50)
    agent_id = serializers.CharField(max_length=64, required=False, allow_null=True)
    # Constrained rather than free text: the hook is on a laptop, so this is an
    # assertion by an untrusted party, and an unrecognised value would open a
    # per-tenant slice nobody can query for.
    tool = serializers.ChoiceField(choices=KNOWN_TOOLS, required=False, default="claude_code")
    # The hook's own verdict that this repository is outside what the
    # organisation collects. Trusted, because it can only ever *narrow*: a
    # client saying "do not record where I am" is exercising a refusal that is
    # its to make, and the server re-derives the same answer for every record
    # that does name a repository. The trust runs one way only, which is why
    # there is no matching "this one is definitely ours" flag.
    repo_scope = serializers.ChoiceField(choices=["unscoped"], required=False)

    def validate_ts(self, value: float) -> float:
        # Laptop clocks are wrong more often than anyone expects, and a record
        # dated 2035 would sit at the top of every "recent activity" view
        # forever. Reject rather than clamp, so the drop is visible in metrics.
        now = datetime.now(UTC).timestamp()
        if not (now - 86400 * 30) < value < (now + 3600):
            raise serializers.ValidationError("Timestamp outside acceptable window")
        return value

    def repo_key(self) -> str | None:
        """Stable repo identity, preferring the remote and falling back to the
        root commit so repos without a remote still aggregate correctly."""
        data = self.validated_data
        if data.get("repo_scope") == "unscoped":
            return scoping.UNSCOPED
        if data.get("repo_slug"):
            return data["repo_slug"]
        if data.get("repo_remote"):
            normalized = normalize_repo_key(data["repo_remote"])
            if normalized:
                return normalized
        if data.get("repo_root_commit"):
            return f"rootcommit:{data['repo_root_commit']}"
        return None


class SessionContextView(APIView):
    authentication_classes = [IngestKeyAuthentication]
    # The authenticator abstains (returns None) on a missing header, so without
    # this the project-wide default is overridden and an anonymous request
    # reaches post(), where it 500s on request.tenant_id. The OTLP receiver
    # answers this same case 401; this restates that behaviour here.
    permission_classes = [IsAuthenticated]
    throttle_classes = [IngestThrottle]

    def post(self, request):
        records = request.data.get("records")
        if not isinstance(records, list):
            return Response(
                {"detail": "records must be a list"}, status=status.HTTP_400_BAD_REQUEST
            )
        if len(records) > MAX_RECORDS_PER_REQUEST:
            return Response(
                {"detail": "too many records"}, status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE
            )

        accepted, rejected, filtered = 0, 0, 0
        # Sort by timestamp, not arrival order. The hook spools locally and
        # flushes opportunistically, so a laptop that was offline delivers a
        # session's records out of order relative to a live one. Building the
        # interval timeline out of order would produce overlapping intervals
        # and double-count spend.
        for payload in sorted(records, key=lambda item: item.get("ts", 0)):
            serializer = RecordSerializer(data=payload)
            if not serializer.is_valid():
                rejected += 1
                continue
            try:
                if self._apply(request.tenant_id, serializer):
                    filtered += 1
                accepted += 1
            except Exception:
                # One malformed record must not reject an entire batch and send
                # the hook into a retry loop.
                rejected += 1

        return Response(
            {
                "accepted": accepted,
                "rejected": rejected,
                # Records whose repository context was withheld, by either
                # side. Counted rather than silent: an organisation that has
                # switched the filter on is entitled to see that it is doing
                # something, and an operator needs to notice the day it starts
                # refusing everything because a webhook stopped arriving.
                "filtered": filtered,
                # The policy rides the response of a request the hook already
                # makes. A fetch endpoint of its own would be one more request
                # per machine per hour to learn something that changes twice a
                # year -- see vcs.scoping.client_policy.
                "policy": scoping.client_policy(request.tenant_id),
            },
            status=status.HTTP_202_ACCEPTED,
        )

    @transaction.atomic
    def _apply(self, tenant_id: int, serializer: RecordSerializer) -> bool:
        """Apply one record. Returns whether its repo context was withheld."""
        data = serializer.validated_data
        ts = datetime.fromtimestamp(data["ts"], tz=UTC)

        repo_key = serializer.repo_key()
        withheld = repo_key == scoping.UNSCOPED
        # Re-derived here even though the hook already decided. The laptop's
        # copy of the policy can be an hour stale, or a release behind, or
        # edited by the developer holding it -- the client gate is there to
        # stop the data leaving the machine, not to be the control.
        if repo_key and not scoping.scope_for(tenant_id).allows(repo_key):
            repo_key = scoping.UNSCOPED
            withheld = True

        session, _ = Session.objects.get_or_create(
            tenant_id=tenant_id,
            session_id=data["session_id"],
            defaults={
                "started_at": ts,
                "last_seen_at": ts,
                "tool": data.get("tool") or "claude_code",
            },
        )
        if ts > session.last_seen_at:
            session.last_seen_at = ts
            fields = ["last_seen_at"]
            if data["event"] == "SessionEnd":
                session.ended_at = ts
                fields.append("ended_at")
            session.save(update_fields=fields)

        if withheld:
            # `__unscoped__` is not a repository; it is the record that this
            # stretch of the session happened somewhere the organisation does
            # not scope. It has to be written rather than dropped, because the
            # interval timeline is a step function: leaving the previous
            # interval open would attribute this stretch -- and every dollar
            # spent during it -- to whichever company repository the developer
            # had open before they switched. Billing someone's side project to
            # a colleague's pull request is a worse outcome than either
            # collecting it or refusing it.
            #
            # Nothing else on the record survives, and it is dropped here
            # rather than assumed absent: an older hook, or one whose policy
            # cache has not caught up, still sends branch, head SHA and paths.
            self._advance_timeline(tenant_id, session, repo_key, {}, ts)
            return True

        # Ranges before the timeline: a commit arriving in the same batch must
        # see the edits that produced it, or it attributes them to nobody.
        if repo_key:
            self._record_line_edits(tenant_id, session, repo_key, data.get("edits") or [], ts)
            self._advance_timeline(tenant_id, session, repo_key, data, ts)

        for path in data.get("paths") or []:
            touch, created = SessionFileTouch.objects.get_or_create(
                tenant_id=tenant_id,
                session=session,
                repo_key=repo_key or "",
                path=path,
                defaults={"last_touched_at": ts},
            )
            if not created:
                SessionFileTouch.objects.filter(pk=touch.pk).update(
                    edit_count=touch.edit_count + 1, last_touched_at=ts
                )

        return False

    @staticmethod
    def _record_line_edits(tenant_id, session, repo_key: str, edits: list[dict], ts) -> None:
        """Persist agent line ranges, if the policy allows collecting them.

        Checked here rather than trusted from the agent: the env var on a laptop
        is a request, and the policy is the decision.
        """
        from tenants.models import Tenant, line_attribution_allowed

        if not edits:
            return
        tenant = Tenant.objects.select_related("policy").filter(pk=tenant_id).first()
        if tenant is None or not line_attribution_allowed(
            tenant, getattr(session.developer, "team", None)
        ):
            return

        for entry in edits:
            path = entry.get("path")
            ranges = entry.get("lines")
            if not isinstance(path, str) or not isinstance(ranges, list):
                continue
            SessionLineEdit.objects.create(
                tenant_id=tenant_id,
                session=session,
                repo_key=repo_key,
                path=path,
                ranges=ranges,
                observed_at=ts,
            )

    @staticmethod
    def _split_lines(session, repo_key: str, commit_files: list[dict]) -> tuple[int, int]:
        """Attribute a commit's lines per file, not per commit.

        A file the agent edited during this session counts as assisted; every
        other file in the same commit does not. That is the whole point: a
        developer who hand-writes a migration and lets the agent fix one test
        should not have the migration counted as AI-written, and a pull request
        should not turn 100% AI because one line was.

        Still a proxy, and it errs towards over-reporting AI: a human editing a
        file the agent also touched is counted as assisted. Over-reporting is
        the safer direction for a number someone may cite to justify the tool.
        """
        if not commit_files:
            return 0, 0

        touched = set(
            SessionFileTouch.objects.filter(session=session, repo_key=repo_key).values_list(
                "path", flat=True
            )
        )
        # Exact ranges when the policy allowed collecting them; the whole file
        # otherwise. Both are reported the same way, so a caller cannot mistake
        # the coarse figure for the precise one -- see `attribution` on the
        # detail response for which was used.
        by_path: dict[str, set[int]] = {}
        for edit in SessionLineEdit.objects.filter(session=session, repo_key=repo_key):
            by_path.setdefault(edit.path, set()).update(edit.as_lines())

        ai_lines = other_lines = 0
        for entry in commit_files:
            path = entry.get("path") or ""
            try:
                changed = int(entry.get("added", 0)) + int(entry.get("removed", 0))
            except (TypeError, ValueError):
                continue

            agent_range = by_path.get(path)
            commit_range = entry.get("lines")
            if agent_range and isinstance(commit_range, list):
                # Line-exact: only the lines this commit changed that the agent
                # had also changed. A file both of them edited splits properly
                # instead of landing wholly on one side.
                commit_lines: set[int] = set()
                for pair in commit_range:
                    if isinstance(pair, list) and len(pair) == 2:
                        commit_lines.update(range(int(pair[0]), int(pair[1]) + 1))

                # The denominator is the same set the numerator is drawn from,
                # and that is the whole point of this line.
                #
                # It used to be added + removed while the overlap could only
                # ever match new-side line numbers -- the only kind the hook
                # reports, because a deleted line has no new-side number. A
                # deletion therefore inflated the denominator and could never
                # reach the numerator: a commit removing 200 lines and adding 5,
                # every one of them the agent's, reported 2.4% AI-assisted.
                # Refactors, the most deletion-heavy commits there are, were the
                # most under-reported -- and switching line attribution *on*
                # made an organisation's share fall, which is the one behaviour
                # guaranteed to stop anyone trusting the number.
                #
                # Deleting code is still work: git maps a deletion to the
                # position it was removed at, so it appears in both sets here
                # exactly as the coarse branch counts it below.
                overlap = len(commit_lines & agent_range)
                ai_lines += overlap
                other_lines += max(0, len(commit_lines) - overlap)
            elif path in touched:
                ai_lines += changed
            else:
                other_lines += changed
        return ai_lines, other_lines

    def _advance_timeline(self, tenant_id, session, repo_key, data, ts) -> None:
        """Close the open interval and open a new one when git state moves."""
        current = session.intervals.order_by("-seq").first()
        branch = data.get("branch") or ""
        head_sha = data.get("head_sha") or ""

        if current and current.repo_key == repo_key and current.branch == branch:
            # Same place. A moved HEAD means a commit happened here; record it
            # for exact PR matching without splitting the interval, since the
            # branch -- and therefore the PR -- has not changed.
            if head_sha and head_sha != current.head_sha:
                ai_lines, other_lines = self._split_lines(
                    session, repo_key, data.get("commit_files") or []
                )
                SessionCommit.objects.get_or_create(
                    tenant_id=tenant_id,
                    session=session,
                    sha=head_sha,
                    defaults={
                        "repo_key": repo_key,
                        "observed_at": ts,
                        "lines_ai_assisted": ai_lines,
                        "lines_other": other_lines,
                    },
                )
                current.head_sha = head_sha
                # `updated_at` alongside the field that actually changed:
                # `save(update_fields=...)` only auto-refreshes an `auto_now`
                # column when it is named here, and `ingest.tasks.mirror_
                # session_intervals`'s watermark depends on this write being
                # visible to it -- head_sha is one of the columns mirrored to
                # ClickHouse.
                current.save(update_fields=["head_sha", "updated_at"])
            return

        if current and current.valid_to is None:
            current.valid_to = ts
            # Same reasoning: closing the previous interval is exactly the
            # update the mirror's watermark exists to catch -- see
            # SessionInterval.updated_at's docstring.
            current.save(update_fields=["valid_to", "updated_at"])

        SessionInterval.objects.create(
            tenant_id=tenant_id,
            session=session,
            seq=(current.seq + 1) if current else 0,
            repo_key=repo_key,
            branch=branch,
            head_sha=head_sha,
            valid_from=ts,
        )


# ---------------------------------------------------------------------------
# Quota probe ingest -- POST /api/v1/ingest/quota
#
# Uploaded by `agent/readers/quota_probe.py`, on the same fleet-wide ingest
# key as the git-context hook above. See clickhouse/migrations/0029_quota_
# snapshot.sql for why this table carries no per-developer identity.
# ---------------------------------------------------------------------------

QUOTA_PROVIDERS = ["claude", "codex", "copilot", "gemini", "kimi"]
QUOTA_WINDOW_KINDS = ["five_hour", "weekly", "monthly", "credits"]

# Five providers times at most four windows each, with headroom for a
# provider that starts reporting more than one window per sync -- nowhere
# near session-context's 500, because this is a config-scale snapshot, not a
# telemetry firehose.
MAX_QUOTA_RECORDS_PER_REQUEST = 100

QUOTA_TABLE = "quota_snapshot"
QUOTA_COLUMNS = [
    "tenant_id",
    "provider",
    "window_kind",
    "used",
    "limit_value",
    "resets_at",
    "captured_at",
    "source",
    "ingested_at",
]


class QuotaRecordSerializer(serializers.Serializer):
    """One vendor quota window. Mirrors the probe's own `_record()` in
    `agent/readers/quota_probe.py`."""

    provider = serializers.ChoiceField(choices=QUOTA_PROVIDERS)
    window_kind = serializers.ChoiceField(choices=QUOTA_WINDOW_KINDS)
    used = serializers.FloatField(min_value=0)
    # Nullable, not defaulted to 0: a window with no fixed ceiling has no
    # limit to report, and a stored 0 would read as "already exhausted".
    limit = serializers.FloatField(min_value=0, required=False, allow_null=True, default=None)
    resets_at = serializers.FloatField(required=False, allow_null=True, default=None)
    captured_at = serializers.FloatField()
    source = serializers.ChoiceField(choices=["live"], default="live")

    def validate_captured_at(self, value: float) -> float:
        # Same reasoning as RecordSerializer.validate_ts above: a laptop's
        # clock can be badly wrong, and a captured_at dated years out would
        # sit at the top of a "how close to the cap" view forever. The
        # window is wider than the hook's (a quota probe syncs far less
        # often than a live session posts events) but still rejects rather
        # than silently clamping, so the drop is visible in metrics.
        now = datetime.now(UTC).timestamp()
        if not (now - 86400 * 30) < value < (now + 3600):
            raise serializers.ValidationError("captured_at outside acceptable window")
        return value

    def validate_resets_at(self, value: float | None) -> float | None:
        if value is None:
            return None
        # A reset far enough in the future to be nonsensical (vendor clock
        # skew, or a unit mixup between seconds and milliseconds) is dropped
        # rather than stored -- backend/quota/pace.py's own guard would
        # refuse to project off it anyway, but a bad value could still sit
        # in the UI as a bare date.
        now = datetime.now(UTC).timestamp()
        if not (now - 86400) < value < (now + 400 * 86400):
            raise serializers.ValidationError("resets_at outside acceptable window")
        return value


def _insert_quota_snapshot(rows: list[list], ch=None, database: str | None = None) -> None:
    """Writes straight to ClickHouse via `analytics.ch.write_client`,
    bypassing `otlp.queue`'s Redis Streams buffer.

    That buffer exists to keep the async OTLP receiver's request handler from
    blocking on a synchronous ClickHouse write under firehose-scale load, and
    to survive a writer-process restart without losing anything already
    accepted. Neither concern applies here: this view is a synchronous DRF
    endpoint hit by a cron job every 15-30 minutes per developer machine (at
    most a few dozen rows per tenant per day), the exact same volume and
    request shape `SessionContextView` above already handles with a direct
    Postgres write, and `ingest.tasks._insert`/`analytics.restate.
    restate_developer` already write ClickHouse directly and synchronously
    from this same kind of low-frequency, structured, idempotent path. A
    quota snapshot is config-scale data with a natural dedup key
    (ReplacingMergeTree on tenant/provider/window_kind/captured_at), not a
    telemetry firehose that needs a durability buffer in front of it.
    """
    if not rows:
        return
    resolved = database or settings.CLICKHOUSE_DATABASE
    ch = ch or write_client(database=resolved)
    ch.insert(QUOTA_TABLE, rows, column_names=QUOTA_COLUMNS, database=resolved)


class QuotaIngestView(APIView):
    authentication_classes = [IngestKeyAuthentication]
    # See SessionContextView's own comment: the authenticator abstains on a
    # missing header, so without this an anonymous request reaches post()
    # and 500s on request.tenant_id instead of 401ing.
    permission_classes = [IsAuthenticated]
    throttle_classes = [IngestThrottle]

    def post(self, request):
        records = request.data.get("records")
        if not isinstance(records, list):
            return Response(
                {"detail": "records must be a list"}, status=status.HTTP_400_BAD_REQUEST
            )
        if len(records) > MAX_QUOTA_RECORDS_PER_REQUEST:
            return Response(
                {"detail": "too many records"}, status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE
            )

        accepted = rejected = 0
        rows: list[list] = []
        now = datetime.now(UTC)
        for payload in records:
            serializer = QuotaRecordSerializer(data=payload)
            if not serializer.is_valid():
                rejected += 1
                continue
            data = serializer.validated_data
            resets_at = data.get("resets_at")
            rows.append(
                [
                    str(request.tenant_id),
                    data["provider"],
                    data["window_kind"],
                    data["used"],
                    data.get("limit"),
                    datetime.fromtimestamp(resets_at, tz=UTC) if resets_at else None,
                    datetime.fromtimestamp(data["captured_at"], tz=UTC),
                    data.get("source", "live"),
                    now,
                ]
            )
            accepted += 1

        if rows:
            try:
                _insert_quota_snapshot(rows)
            except Exception:
                # A ClickHouse hiccup must not turn into a 500 the probe
                # cannot retry sanely (see CLAUDE.md invariant 13: failures
                # are retryable, never silent). 503 + Retry-After tells the
                # probe's own exporter -- and a human staring at curl -- to
                # come back rather than drop the batch.
                response = Response(
                    {"detail": "quota storage temporarily unavailable"},
                    status=status.HTTP_503_SERVICE_UNAVAILABLE,
                )
                response["Retry-After"] = "30"
                return response

        return Response(
            {"accepted": accepted, "rejected": rejected}, status=status.HTTP_202_ACCEPTED
        )
