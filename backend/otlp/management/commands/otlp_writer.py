"""Drains the ingest streams into ClickHouse.

Run as its own deployment, scaled independently of the web tier:

    python manage.py otlp_writer --stream events

`--consumer` defaults to the container hostname, which is unique per replica
under `docker compose up --scale`; pass it explicitly only to override that.

The receiver optimises for latency, this optimises for insert size. ClickHouse
wants few large inserts; every small insert creates a part that must later be
merged, and a fleet of laptops exporting every five seconds would otherwise
produce hundreds of parts a second. So this waits for either a full batch or a
deadline, whichever comes first.
"""

from __future__ import annotations

import json
import logging
import os
import signal as signal_module
import socket
import time
import uuid
from datetime import UTC, datetime

import clickhouse_connect
import redis
from clickhouse_connect.driver.exceptions import ClickHouseError
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from common.metrics import (
    WRITER_INSERT_SECONDS,
    WRITER_PENDING_ENTRIES,
    WRITER_RECLAIMED_TOTAL,
    WRITER_ROWS_TOTAL,
    start_metrics_server,
)
from otlp.enrich import enrich_event, enrich_metric
from otlp.queue import (
    CONSUMER_GROUP,
    DEAD_LETTER_MAXLEN,
    STREAM_EVENTS,
    STREAM_METRICS,
    dead_letter_stream,
    ensure_groups_sync,
)


def _ts(ts_nano: int) -> datetime:
    """OTLP nanoseconds to a value clickhouse-connect can write.

    Both raw tables store ts as DateTime64(3), and the driver's writer calls
    .timestamp() on whatever it is given -- a float epoch raises AttributeError
    at insert time, not at decode time, so it surfaces as a writer crash loop
    well downstream of the record that caused it.
    """
    return datetime.fromtimestamp(ts_nano / 1e9, tz=UTC)


logger = logging.getLogger(__name__)

# Tuned for ClickHouse's part-merge behaviour rather than for latency. At
# roughly 200 exports/second this flushes every few seconds anyway.
TARGET_ROWS = 50_000
MAX_WAIT_SECONDS = 5
READ_COUNT = 200

# Long enough that a healthy writer mid-batch is never stolen from, short enough
# that a crashed one's backlog is picked up within a minute.
CLAIM_MIN_IDLE_MS = 60_000
CLAIM_INTERVAL_SECONDS = 30

# Must exceed the loop's longest possible gap between refreshes -- a blocking
# xreadgroup (up to 1s) plus the longest outage backoff sleep (up to
# OUTAGE_BACKOFF_MAX_SECONDS) -- or a live writer's own registration could
# expire out from under it and let a second process claim the same identity.
IDENTITY_TTL_SECONDS = 120

# An outage is waited out, not counted: three quick attempts cannot tell a
# ClickHouse restart from a poison batch, and the exporter has already been
# told the data was accepted. The ceiling exists so a writer that has been
# unable to insert for half an hour restarts (compose restarts it) with a
# traceback an operator sees, rather than looking alive while doing nothing.
OUTAGE_BACKOFF_INITIAL_SECONDS = 1.0
OUTAGE_BACKOFF_MAX_SECONDS = 30.0
OUTAGE_GIVE_UP_SECONDS = 30 * 60

# Bounded retry for the final flush on shutdown. Unacked entries are safe --
# `_reclaim` picks them up on the next start -- so a traceback on every
# deploy would be worse than a log line.
SHUTDOWN_FLUSH_ATTEMPTS = 3

# Server error codes that mean "try again later", not "this data is bad". A
# memory-limit or too-many-parts rejection clears on its own once merges catch
# up; dead-lettering on it would throw away good rows for a condition the next
# attempt does not have.
TRANSIENT_CODES = frozenset({159, 202, 209, 210, 236, 241, 252, 394})

# Errors where the *schema* or *permissions* are wrong. Bisecting would
# dead-letter every row for a condition only an operator can fix, so these
# stall the writer loudly instead, like an outage.
SCHEMA_CODES = frozenset({16, 60, 62, 81, 164, 497})


def classify_failure(exc: BaseException) -> str:
    """'outage' | 'schema' | 'rejected'.

    clickhouse-connect raises OperationalError with code=None for anything
    it could not get an answer to (refused, timeout, remote close) and a
    coded DatabaseError/OperationalError when the server answered with an
    error; the code, not the class, is what tells the two apart.
    """
    code = getattr(exc, "code", None)
    if not isinstance(exc, ClickHouseError) or code is None or code in TRANSIENT_CODES:
        return "outage"
    if code in SCHEMA_CODES:
        return "schema"
    return "rejected"


EVENT_COLUMNS = [
    "tenant_id",
    "ts",
    "event_name",
    "event_uid",
    "session_id",
    "user_email",
    "user_account_uuid",
    "organization_id",
    "team_id",
    "trace_id",
    "span_id",
    "attributes",
    "resource",
    # Derived here, not in a materialised view: prices live in Postgres.
    "tool",
    "tool_version",
    "developer_id",
    "tokens_reasoning",
    "billing_unit",
    "billing_qty_micros",
    "context_source",
    "cost_usd_derived_micros",
    "cost_basis",
    "billing_mode",
]
METRIC_COLUMNS = [
    "tenant_id",
    "ts",
    "metric_name",
    "value",
    "is_delta",
    "session_id",
    "user_email",
    "team_id",
    "attributes",
    "resource",
    # Derived here for the same reason the event columns are: prices live in
    # Postgres, so no materialised view can compute them.
    "developer_id",
    "tool",
    "tool_version",
    "model",
    "token_type",
    "tokens",
    "query_source",
    "billing_mode",
    "cost_usd_derived_micros",
    "cost_usd_vendor_micros",
    "cost_basis",
]


def _stable_event_uid(row: dict) -> uuid.UUID:
    """Deterministic row identity for one event.

    `event_raw.event_uid` defaulted to `generateUUIDv4()`, so a batch the writer
    replayed after a crash-between-insert-and-ack produced a *different* UUID and
    double-counted the same request -- the dedup-on-request_id the ack comment
    promised never existed on the event path. Deriving it here, the way the
    metric path already does (migration 0018), makes a replayed batch yield the
    same identity so duplicates collapse at the `v_request_attributed` GROUP BY.

    Prefers the CLI's own `request_id` when it is present (a vendor-guaranteed
    unique per request), and falls back to a hash of every stable field the row
    carries -- tenant, session, timestamp, model, and the full sorted attribute
    map -- so any future vendor label discriminates without another migration.
    """
    attributes = row.get("attributes") or {}
    request_id = (attributes.get("request_id") or "").strip()
    if request_id:
        return uuid.uuid5(uuid.NAMESPACE_URL, f"{row['tenant_id']}|event|request_id|{request_id}")

    key_parts = [
        row["tenant_id"],
        "event",
        attributes.get("session.id", ""),
        str(row.get("ts_nano", "")),
        row.get("event_name", ""),
        attributes.get("model", ""),
    ]
    key_parts.extend(f"{k}={v}" for k, v in sorted((attributes or {}).items()))
    key = "|".join(key_parts)
    return uuid.uuid5(uuid.NAMESPACE_URL, key)


class Command(BaseCommand):
    help = "Drain an OTLP ingest stream into ClickHouse"

    def add_arguments(self, parser):
        parser.add_argument("--stream", choices=["events", "metrics"], required=True)
        # Defaults to the container hostname, which `docker compose up --scale`
        # already makes unique per replica -- a fixed default shared by every
        # replica is what let two processes claim the same consumer identity.
        parser.add_argument("--consumer", default=socket.gethostname())

    def handle(self, *args, **options):
        stream = STREAM_EVENTS if options["stream"] == "events" else STREAM_METRICS
        consumer = options["consumer"]

        # 0 disables: a deployment that scrapes some other way should not be
        # forced to open a port nothing reads. `start_metrics_server` binds
        # its own daemon thread, so this does not need one of its own.
        if settings.WRITER_METRICS_PORT:
            bound_port = start_metrics_server(settings.WRITER_METRICS_PORT)
            logger.info("Writer metrics on :%d", bound_port)

        self.running = True
        # Finish the batch in hand before exiting. Killing mid-batch would leave
        # entries pending in the consumer group; they would be reclaimed and
        # re-inserted, and ClickHouse has no unique constraint to save us.
        for sig in (signal_module.SIGTERM, signal_module.SIGINT):
            signal_module.signal(sig, lambda *_: setattr(self, "running", False))

        redis_client = redis.from_url(settings.REDIS_URL, decode_responses=False)
        ensure_groups_sync(redis_client)
        self._register_identity(redis_client, options["stream"], consumer)
        ch = clickhouse_connect.get_client(
            host=settings.CLICKHOUSE_HOST,
            port=settings.CLICKHOUSE_PORT,
            username=settings.CLICKHOUSE_USER,
            password=settings.CLICKHOUSE_PASSWORD,
            # Not a literal "tokenomics": a hardcoded default here once silently
            # coincided with settings.CLICKHOUSE_DATABASE in every deployment
            # that had ever been tested, and stops coinciding the moment a
            # deployment configures a different name -- an empty dashboard
            # with 200 on every export and no error anywhere.
            database=settings.CLICKHOUSE_DATABASE,
            # A stuck ClickHouse must eventually release the writer rather than
            # holding a claim loop open for the HTTP client's 300s read default.
            # 60s is long enough for a large insert, short enough that a
            # poisoned connection does not wedge the whole tenant's stream.
            connect_timeout=10,
            send_receive_timeout=60,
            # 2 retries, so a transient HTTP drop does not lose a batch that
            # the exporter has already told the CLI was accepted.
            query_retries=2,
        )

        buffer: list[dict] = []
        pending_ids: list[bytes] = []
        # Set once a flush fails with an outage or schema classification, and
        # cleared on the next successful flush. While it is set the loop stops
        # reading: taking on more entries while the ones in hand cannot land
        # only grows the eventual unacked backlog, it does not help drain it.
        outage_since: float | None = None
        backoff = OUTAGE_BACKOFF_INITIAL_SECONDS
        deadline = time.monotonic() + MAX_WAIT_SECONDS
        claim_cursor = b"0-0"
        next_claim = 0.0

        try:
            while self.running:
                # Refreshed every iteration, including the outage backoff's
                # `continue` back to the top: IDENTITY_TTL_SECONDS has to
                # outlast the longest gap between refreshes, not the longest
                # gap between successful flushes.
                self._refresh_identity(redis_client, options["stream"], consumer)

                if outage_since is None:
                    # Reclaim before reading. `>` returns only never-delivered
                    # entries, so anything a crashed writer was holding is
                    # invisible to it and would sit pending forever -- the
                    # exporter has long since dropped its copy, which makes that
                    # silent, permanent data loss. Skipped while an outage is open:
                    # a reclaimed entry would only pile into the same buffer that
                    # cannot land, for no benefit.
                    if time.monotonic() >= next_claim:
                        claim_cursor, claimed = self._reclaim(
                            redis_client, stream, consumer, claim_cursor
                        )
                        next_claim = time.monotonic() + CLAIM_INTERVAL_SECONDS
                        for message_id, fields in claimed:
                            pending_ids.append(message_id)
                            try:
                                buffer.extend(self._decode_entry(fields))
                            except (ValueError, KeyError):
                                logger.error(
                                    "Dropping malformed reclaimed entry %s",
                                    message_id,
                                    extra={"request_id": self._entry_rid(fields)},
                                )

                    entries = redis_client.xreadgroup(
                        CONSUMER_GROUP,
                        consumer,
                        {stream: ">"},
                        count=READ_COUNT,
                        block=1000,
                    )
                    for _, messages in entries or []:
                        for message_id, fields in messages:
                            pending_ids.append(message_id)
                            try:
                                buffer.extend(self._decode_entry(fields))
                            except (ValueError, KeyError):
                                # Undecodable entry: ack it so it does not block the
                                # group forever, and count it as lost.
                                logger.error(
                                    "Dropping malformed stream entry %s",
                                    message_id,
                                    extra={"request_id": self._entry_rid(fields)},
                                )

                expired = time.monotonic() >= deadline
                if buffer and (len(buffer) >= TARGET_ROWS or expired or outage_since is not None):
                    try:
                        self._flush(ch, options["stream"], buffer, redis_client)
                    except Exception as exc:
                        outage_since, backoff = self._handle_flush_failure(
                            exc, outage_since, backoff
                        )
                        continue
                    # Ack only after the insert returns. A crash between insert and
                    # ack duplicates a batch; a crash between ack and insert loses
                    # one. Duplicates are recoverable by deduplicating on the
                    # request_id, lost data is not.
                    redis_client.xack(stream, CONSUMER_GROUP, *pending_ids)
                    buffer.clear()
                    pending_ids.clear()
                    outage_since = None
                    backoff = OUTAGE_BACKOFF_INITIAL_SECONDS

                if expired:
                    deadline = time.monotonic() + MAX_WAIT_SECONDS

            if buffer:
                self._flush_at_shutdown(
                    ch, redis_client, stream, options["stream"], buffer, pending_ids
                )
        finally:
            self._release_identity(redis_client, options["stream"], consumer)

    def _handle_flush_failure(
        self, exc: Exception, outage_since: float | None, backoff: float
    ) -> tuple[float, float]:
        """Advance the outage's backoff, or give up once it has run too long.

        Only reached for an outage/schema classification -- `_flush` already
        resolved a genuine rejection internally, so anything that propagates
        this far is "cannot reach or cannot complete right now", not "this
        data is bad". Returns the (possibly newly-set) outage_since and the
        next backoff to use.
        """
        now = time.monotonic()
        if outage_since is None:
            outage_since = now
        elif now - outage_since > OUTAGE_GIVE_UP_SECONDS:
            # Entries stay unacked; `_reclaim` picks them up when a restart
            # (compose restarts a crashed writer) brings ClickHouse back.
            raise CommandError(
                "ClickHouse unavailable for 30 minutes; exiting so the batch is reclaimed "
                "by a restart"
            ) from exc
        logger.warning("ClickHouse insert failing (%s); backing off %.0fs", exc, backoff)
        time.sleep(backoff)
        return outage_since, min(backoff * 2, OUTAGE_BACKOFF_MAX_SECONDS)

    def _flush_at_shutdown(
        self, ch, redis_client, stream: str, kind: str, buffer: list[dict], pending_ids: list
    ) -> None:
        """Best-effort final flush. Unacked entries are safe -- `_reclaim`
        recovers them on the next start -- so a traceback on every deploy
        would be strictly worse than logging and exiting cleanly.
        """
        for attempt in range(1, SHUTDOWN_FLUSH_ATTEMPTS + 1):
            try:
                self._flush(ch, kind, buffer, redis_client)
            except Exception:
                if attempt >= SHUTDOWN_FLUSH_ATTEMPTS:
                    logger.error(
                        "Exiting with %d rows unacked; they will be reclaimed", len(buffer)
                    )
                    return
                time.sleep(2.0)
                continue
            redis_client.xack(stream, CONSUMER_GROUP, *pending_ids)
            return

    @staticmethod
    def _entry_rid(fields: dict) -> str | None:
        """The receiver's request id for one stream entry, if it carried one.

        Entries published before this field existed (or published outside a
        request) have no `rid` -- decode must not treat that as malformed.
        """
        rid = fields.get(b"rid")
        return rid.decode() if rid is not None else None

    @classmethod
    def _decode_entry(cls, fields: dict) -> list[dict]:
        """Unpack one stream entry's batch, tagging each row with the request
        id that produced it.

        `_rid` rides along on the row dict only as far as `_flush`'s own
        skip/dead-letter paths, which is what lets "tenant X's 14:00 export
        went missing" be traced from this log line back to the receiver
        request that published it -- it is stripped before anything reaches
        `_event_row`/`_metric_row`'s explicit column list, so it never lands
        in ClickHouse.
        """
        rid = cls._entry_rid(fields)
        records = json.loads(fields[b"batch"])
        if rid is not None:
            for record in records:
                record["_rid"] = rid
        return records

    @staticmethod
    def _identity_key(stream: str, consumer: str) -> str:
        return f"otlp:writer:{stream}:{consumer}"

    @classmethod
    def _register_identity(cls, redis_client, stream: str, consumer: str) -> None:
        """Refuse to start if another live writer already holds this identity.

        Two processes sharing one consumer name is invisible until
        `XAUTOCLAIM` hands one of them the entries the other is holding
        mid-batch -- both insert them, and nothing anywhere reports an error.
        `NX` makes the check-and-claim a single atomic operation; the `EX`
        ceiling means a crashed writer's identity self-clears within
        IDENTITY_TTL_SECONDS rather than locking the name out forever.
        """
        key = cls._identity_key(stream, consumer)
        if not redis_client.set(key, os.getpid(), nx=True, ex=IDENTITY_TTL_SECONDS):
            raise CommandError(
                f"consumer {consumer} on {stream} is already live; pass a unique --consumer"
            )

    @classmethod
    def _refresh_identity(cls, redis_client, stream: str, consumer: str) -> None:
        redis_client.expire(cls._identity_key(stream, consumer), IDENTITY_TTL_SECONDS)

    @classmethod
    def _release_identity(cls, redis_client, stream: str, consumer: str) -> None:
        redis_client.delete(cls._identity_key(stream, consumer))

    @staticmethod
    def _reclaim(redis_client, stream: str, consumer: str, cursor: bytes):
        """Take over entries a dead consumer left pending.

        Bounded per call so a large backlog is drained across several passes
        instead of one insert big enough to fail on its own. Also the one
        place `tokenomics_writer_pending_entries` is sampled: this already runs on
        `CLAIM_INTERVAL_SECONDS`, so XPENDING's own summary form (cheap: one
        call, not one per pending entry) rides the same cadence for free.
        """
        try:
            cursor, messages, _ = redis_client.xautoclaim(
                stream,
                CONSUMER_GROUP,
                consumer,
                min_idle_time=CLAIM_MIN_IDLE_MS,
                start_id=cursor,
                count=READ_COUNT,
            )
        except redis.ResponseError:
            # No group yet, or a Redis too old for XAUTOCLAIM. Neither is worth
            # taking the writer down for; new entries still flow.
            logger.exception("Could not reclaim pending entries on %s", stream)
            return b"0-0", []

        if messages:
            logger.warning("Reclaimed %d pending entries on %s", len(messages), stream)
            WRITER_RECLAIMED_TOTAL.labels(stream=stream).inc(len(messages))

        try:
            summary = redis_client.xpending(stream, CONSUMER_GROUP)
            WRITER_PENDING_ENTRIES.labels(stream=stream).set(summary.get("pending", 0))
        except redis.ResponseError:
            # Same "no group yet" case as above; the gauge just stays at
            # whatever it last was, which is honest -- there is nothing new
            # to report.
            pass

        return cursor, messages

    def _flush(self, ch, kind: str, rows: list[dict], redis_client=None) -> tuple[int, int]:
        """Insert one batch, dead-lettering only the rows ClickHouse actually
        rejects. Returns (inserted, dead).

        `redis_client` defaults to None because a caller that never triggers a
        rejection (every unit test that only exercises row-building) has no
        need to supply one; it is required in practice whenever an insert can
        fail with a coded rejection.
        """
        stream = STREAM_EVENTS if kind == "events" else STREAM_METRICS
        if kind == "events":
            table, columns, build = "event_raw", EVENT_COLUMNS, self._event_row
        else:
            table, columns, build = "metric_raw", METRIC_COLUMNS, self._metric_row

        # One malformed record must not reject an entire batch and send the
        # stream back into retry: the same boundary `ingest.views` applies to
        # hook records, for the same reason -- a redelivered batch that fails
        # again is a stalled consumer group, not a recoverable hiccup. Skipped
        # rows are counted, never silent.
        built: list[list] = []
        raw: list[dict] = []
        skipped = 0
        for row in rows:
            try:
                built.append(build(row))
                raw.append(row)
            except Exception:
                skipped += 1
                logger.exception(
                    "Dropping undecodable %s row", kind, extra={"request_id": row.get("_rid")}
                )

        if skipped:
            logger.error("Skipped %d malformed %s rows in one flush", skipped, kind)
            WRITER_ROWS_TOTAL.labels(stream=stream, outcome="skipped").inc(skipped)

        inserted, dead = self._insert_or_dead_letter(
            ch, redis_client, kind, table, columns, built, raw
        )
        if dead:
            # Once per flush, never per row: a rejected 50,000-row batch must
            # not produce 50,000 log lines.
            logger.error("Dead-lettered %d %s rows to %s", dead, kind, dead_letter_stream(stream))
        return inserted, dead

    def _insert_or_dead_letter(
        self,
        ch,
        redis_client,
        kind: str,
        table: str,
        columns: list[str],
        built: list[list],
        raw_rows: list[dict],
    ) -> tuple[int, int]:
        """Try the insert; on a genuine rejection, bisect down to the bad row(s).

        An outage or schema failure re-raises unchanged -- the caller backs off
        and retries the whole batch, nothing here was ClickHouse's final answer
        about the data. A "rejected" failure means the server evaluated the
        request and refused it, so the only way to save the good rows is to
        find the bad ones: halve the batch and recurse, which costs at most
        O(n log n) inserts in the worst case of one bad row among n, and only
        runs on a genuine rejection rather than on every flush.
        """
        if not built:
            return 0, 0

        stream = STREAM_EVENTS if kind == "events" else STREAM_METRICS
        started = time.monotonic()
        try:
            ch.insert(table, built, column_names=columns)
            WRITER_INSERT_SECONDS.labels(stream=stream).observe(time.monotonic() - started)
            WRITER_ROWS_TOTAL.labels(stream=stream, outcome="inserted").inc(len(built))
            return len(built), 0
        except Exception as exc:
            outcome = classify_failure(exc)
            if outcome != "rejected":
                logger.exception(
                    "ClickHouse insert failed for %d %s rows (%s)", len(built), kind, outcome
                )
                # Re-raise so the entries stay unacked and are redelivered.
                # Silently dropping here would be invisible data loss.
                raise

            if len(built) == 1:
                redis_client.xadd(
                    dead_letter_stream(stream),
                    {
                        "kind": kind.encode(),
                        "error": str(exc)[:2000].encode(),
                        "row": json.dumps(raw_rows[0], default=str).encode(),
                    },
                    maxlen=DEAD_LETTER_MAXLEN,
                    approximate=True,
                )
                WRITER_ROWS_TOTAL.labels(stream=stream, outcome="dead_lettered").inc()
                return 0, 1

            mid = len(built) // 2
            inserted_a, dead_a = self._insert_or_dead_letter(
                ch, redis_client, kind, table, columns, built[:mid], raw_rows[:mid]
            )
            inserted_b, dead_b = self._insert_or_dead_letter(
                ch, redis_client, kind, table, columns, built[mid:], raw_rows[mid:]
            )
            return inserted_a + inserted_b, dead_a + dead_b

    @staticmethod
    def _event_row(row: dict) -> list:
        enrich_event(row)
        attributes = row.get("attributes") or {}
        resource = row.get("resource") or {}
        return [
            row["tenant_id"],
            _ts(row["ts_nano"]),
            row["event_name"],
            _stable_event_uid(row),
            # Promoted out of the attribute map because every query filters or
            # groups on them; the rest stay in the map for ad-hoc use.
            attributes.get("session.id", ""),
            attributes.get("user.email", ""),
            attributes.get("user.account_uuid", ""),
            attributes.get("organization.id", ""),
            resource.get("team.id", ""),
            row.get("trace_id", ""),
            row.get("span_id", ""),
            attributes,
            resource,
            row["tool"],
            row["tool_version"],
            row["developer_id"],
            row["tokens_reasoning"],
            row["billing_unit"],
            row["billing_qty_micros"],
            row["context_source"],
            row["cost_usd_derived_micros"],
            row.get("cost_basis", ""),
            row["billing_mode"],
        ]

    @staticmethod
    def _metric_row(row: dict) -> list:
        enrich_metric(row)
        attributes = row.get("attributes") or {}
        resource = row.get("resource") or {}
        return [
            row["tenant_id"],
            _ts(row["ts_nano"]),
            row["metric_name"],
            row["value"],
            row["is_delta"],
            attributes.get("session.id", ""),
            attributes.get("user.email", ""),
            resource.get("team.id", ""),
            attributes,
            resource,
            row["developer_id"],
            row["tool"],
            row["tool_version"],
            row["model"],
            row["token_type"],
            row["tokens"],
            row["query_source"],
            row["billing_mode"],
            row["cost_usd_derived_micros"],
            row["cost_usd_vendor_micros"],
            row.get("cost_basis", ""),
        ]
