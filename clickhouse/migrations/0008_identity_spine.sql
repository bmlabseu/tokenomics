-- The identity spine, mirrored from Postgres.
--
-- Postgres stays the source of truth: nothing here is ever read back as
-- configuration. These two tables exist so a fact can be joined to the person
-- behind an observed identifier, and to the team that person was on *at the
-- time of the fact* -- not the team they are on today.

CREATE TABLE IF NOT EXISTS tokenomics.identity_account
(
    tenant_id           LowCardinality(String),
    -- {source}:{Type}:{connection_id}:{pk}. Deterministic, so a re-mirror
    -- replaces a row instead of adding one.
    account_domain_id   String,
    kind                LowCardinality(String),
    value               String,
    -- '__unassigned__' when the ladder could not place it. The spend still
    -- counts in the org total; it is simply on nobody's name.
    user_id             String,
    is_bot              Bool,
    -- Which rung matched: vcs_commit_pair | saml_external | exact_email |
    -- noreply | local_part | manual.
    method              LowCardinality(String),
    confidence          Float32,
    updated_at          DateTime DEFAULT now()
)
ENGINE = ReplacingMergeTree(updated_at)
ORDER BY (tenant_id, kind, value);

CREATE TABLE IF NOT EXISTS tokenomics.team_enrollment
(
    tenant_id           LowCardinality(String),
    user_id             String,
    team_id             LowCardinality(String),
    valid_from          DateTime64(3),
    -- Far-future rather than NULL, so `ts >= valid_from AND ts < valid_to`
    -- needs no COALESCE and stays a plain range predicate.
    valid_to            DateTime64(3),
    updated_at          DateTime DEFAULT now()
)
ENGINE = ReplacingMergeTree(updated_at)
ORDER BY (tenant_id, user_id, valid_from);

-- FINAL folded in once, so callers cannot forget it and read a superseded row.
CREATE VIEW IF NOT EXISTS tokenomics.v_identity_account AS
SELECT
    tenant_id,
    account_domain_id,
    kind,
    value,
    user_id,
    is_bot,
    method,
    confidence
FROM tokenomics.identity_account FINAL;

-- Resolving a fact's team is a range join against this view, keyed on the
-- fact's own timestamp:
--
--   SELECT f.*, coalesce(e.team_id, '__unassigned__')
--   FROM fact f
--   LEFT JOIN tokenomics.v_team_enrollment e
--     ON e.tenant_id = f.tenant_id AND e.user_id = f.user_id
--    AND f.ts >= e.valid_from AND f.ts < e.valid_to
--
-- Joining on "the current team" instead is the mistake this table exists to
-- prevent: a March move would silently restate February.
CREATE VIEW IF NOT EXISTS tokenomics.v_team_enrollment AS
SELECT
    tenant_id,
    user_id,
    team_id,
    valid_from,
    valid_to
FROM tokenomics.team_enrollment FINAL;
