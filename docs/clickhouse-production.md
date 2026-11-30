# ClickHouse in production

`docker compose up` ships one ClickHouse container with one user (`tokenomics`,
from `CLICKHOUSE_USER`/`CLICKHOUSE_PASSWORD`) that both the OTLP writer and
every analytical read go through. That is the right default for a first
deployment and the wrong one to leave in place indefinitely: it means a bug
in `analytics.guard.TenantQuery` (or a caller that bypasses it entirely) runs
with write access to every fact table, and it means one server with no
replica is the only copy of every tenant's billing-grade history. This page
covers the three things that change as a deployment grows: splitting the
writer and reader identities, encrypting the data at rest, and what moving to
a replicated cluster would actually change in this schema. None of the three
are required to run the product; all three are worth doing before this
deployment is the record a customer's invoice depends on.

## User split

`analytics.guard.TenantQuery` already pins `readonly=2`,
`max_execution_time`, `max_result_rows`, `max_bytes_to_read` and
`max_memory_usage` on every connection it opens -- see that module's own
comment for why: a caller-side setting is only as good as every caller
remembering to set it, so the same ceiling belongs on the server too, where
it holds even against code that never went through `TenantQuery` at all (a
bug, a future script, `clickhouse-client` run by hand against production).

`deploy/clickhouse/prod-users.xml` defines that ceiling as a ClickHouse
profile, `tokenomics_read`, and is mounted into the `clickhouse` container
unconditionally -- it carries no secret, so there is nothing unsafe about
every deployment having the profile available. It does not create a user:
a user needs a password, and a password does not belong in a file checked
into a repository. Create one after first start:

```bash
docker compose exec clickhouse clickhouse-client \
  --user tokenomics --password "$CLICKHOUSE_PASSWORD" \
  -q "CREATE USER IF NOT EXISTS tokenomics_ro IDENTIFIED BY '<a-generated-password>' SETTINGS PROFILE 'tokenomics_read'"
```

Then tell the application about it:

```bash
CLICKHOUSE_READ_USER=tokenomics_ro
CLICKHOUSE_READ_PASSWORD=<the-same-password>
```

`analytics/guard.py` reads these two variables and falls back to
`CLICKHOUSE_USER`/`CLICKHOUSE_PASSWORD` when they are unset, so this is
opt-in: a deployment that never runs the `CREATE USER` step keeps working
exactly as it does today, with the writer credential serving reads. The
client-side ceilings in `TenantQuery` do not change either way -- the
separate user buys defence in depth, not a different set of limits.

The writer (`tokenomics`) keeps the stock `default` profile. It is trusted
application code -- the OTLP writer, migrations, `analytics.tasks.rebuild`
-- operating on its own tables, not a caller-facing query surface, so giving
it a ceiling here would only risk breaking a legitimate backfill for no
security benefit `tokenomics_read` does not already provide on the side that
actually faces a request.

## Encryption at rest

Two independent layers, either or both:

**Disk-level, outside ClickHouse.** The simplest and most portable option:
put `chdata` (the named volume `docker-compose.yml` mounts at
`/var/lib/clickhouse`) on encrypted block storage. On AWS, an encrypted EBS
volume; on any Linux host, LUKS under the volume's mount point. ClickHouse
sees a normal filesystem either way and needs no configuration change. This
is what most operators should reach for first: it costs nothing in query
performance, needs no key management inside the application, and covers
every file ClickHouse writes, including the parts a native `BACKUP` command
produces under `deploy/clickhouse/backups.xml`'s disk.

**ClickHouse's own encrypted disk**, for column-level control or a host
where the platform gives no encrypted-volume option. A sample
`storage_configuration` (add alongside `deploy/clickhouse/dev-config.xml`'s
pattern, in a new `config.d/` file, never in this repository with a real key
in it):

```xml
<clickhouse>
    <storage_configuration>
        <disks>
            <encrypted_disk>
                <type>encrypted</type>
                <disk>default</disk>
                <path>encrypted/</path>
                <key_hex from_env="CLICKHOUSE_DISK_ENCRYPTION_KEY_HEX"/>
            </encrypted_disk>
        </disks>
        <policies>
            <encrypted_policy>
                <volumes>
                    <encrypted_volume>
                        <disk>encrypted_disk</disk>
                    </encrypted_volume>
                </volumes>
            </encrypted_policy>
        </policies>
    </storage_configuration>
</clickhouse>
```

Every table would then need `SETTINGS storage_policy = 'encrypted_policy'`
added to its `CREATE TABLE` in a migration -- a real schema change, not a
server-config-only flip, and one best done once, early, rather than
migrated table-by-table on a production system with 400 days of history.
`key_hex` is a 32-byte AES-256 key; losing it loses the data it encrypted
exactly as thoroughly as losing the disk would.

## Replication

Not implemented, and not close to a drop-in change. Every table in
`clickhouse/migrations/` uses a plain `MergeTree`/`AggregatingMergeTree`
engine. Moving to `ReplicatedMergeTree` (or `ReplicatedReplacingMergeTree`
for `fact_api_request`, since migration 0025) needs, at minimum:

- **ZooKeeper or ClickHouse Keeper**, a coordination service this compose
  file does not run and that changes the operational surface: another
  process to back up, monitor and upgrade in lock-step with ClickHouse
  itself.
- **A `zookeeper_path`/`replica_name` pair per table**, conventionally
  templated from a macro (`{shard}`/`{replica}`) rather than hand-written per
  migration -- every `CREATE TABLE` in every migration file changes shape.
- **No change to `ORDER BY`.** Replication is an engine-family swap, not a
  key change; `fact_api_request`'s `(tenant_id, toDate(ts), session_id, ts,
  request_uid)` and every other table's sort key stay exactly as migrated.
- **A migration story for materialised views**, which attach to a specific
  underlying table by UUID under the `Atomic` database engine (migration
  0025's own header describes exactly this problem for a same-server rename;
  a replication migration is the same problem at cluster scope).
- **A decision on read routing**: `analytics.guard`'s per-thread client
  connects to one host. A replicated cluster wants either a load balancer in
  front of the replicas or `clickhouse_connect`'s own multi-host client
  configuration, and `TenantQuery`'s settings (readonly, the byte/memory
  ceilings) need to apply the same way on whichever replica answers.

None of this is needed to survive a single disk failure with backups (see
[`operations.md`](operations.md#backup-and-restore)); it is what buys no
downtime during a failure, and it is worth doing once real tenant volumes
make a restore's duration itself a problem the backup drill does not solve.
