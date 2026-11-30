"""Response shapes, for the schema only.

These views read ClickHouse and return dicts, so there is nothing to serialise
*through*. They exist so drf-spectacular emits a response body instead of an
empty object, which is what lets the SPA generate its types rather than
hand-maintain them.
"""

from __future__ import annotations

from rest_framework import serializers


class MetricSerializer(serializers.Serializer):
    """The envelope every numeric field travels in. See CLAUDE.md invariant 6."""

    value = serializers.IntegerField(allow_null=True, help_text="Null when suppressed.")
    unit = serializers.CharField()
    attribution = serializers.DictField(child=serializers.IntegerField(), required=False)
    estimated = serializers.BooleanField()
    suppressed = serializers.BooleanField()


class RatioMetricSerializer(MetricSerializer):
    """The same envelope, for a 0-1 rate or a continuous average.

    `Metric.value` is already typed `int | float | None`; only the schema
    needed a second shape, because `MetricSerializer.value` is an
    `IntegerField` for the (far more common) integer-count and integer-micros
    fields, and a rate or an average is not, in general, a whole number.
    """

    value = serializers.FloatField(allow_null=True, help_text="Null when nothing was measured.")


class UnpricedModelSerializer(serializers.Serializer):
    """One model this tenant ran that the price book has no rate for."""

    provider = serializers.CharField()
    model = serializers.CharField()
    first_seen_at = serializers.DateTimeField()


class CoverageSerializer(serializers.Serializer):
    """Always shown beside a per-PR breakdown; a share without a denominator misleads."""

    exact = serializers.IntegerField()
    inferred_strong = serializers.IntegerField()
    inferred_weak = serializers.IntegerField()
    unattributed = serializers.IntegerField()
    total = serializers.IntegerField()
    attributed_pct = serializers.FloatField(allow_null=True)

    # Price-book confidence (Feature 2c), counted in requests rather than
    # money: a $0 line item and an unpriced one look identical in a cost
    # column, so the distinguishing figure has to live beside it, not in it.
    priced_complete = serializers.IntegerField(help_text="Every token type on the request priced.")
    priced_floor = serializers.IntegerField(
        help_text="Priced, but at least one token type's rate is a floor (e.g. an "
        "undifferentiated cache-write count)."
    )
    priced_estimated = serializers.IntegerField(
        help_text="Priced from a char-count token estimate, not a vendor-reported count."
    )
    priced_unpriced = serializers.IntegerField(
        help_text="No price book entry matched; cost on these requests is 0, not free."
    )
    priced_unrecorded = serializers.IntegerField(
        help_text="Written before cost_basis existed; carries no confidence flag at all."
    )
    unpriced_models = UnpricedModelSerializer(many=True)


class TeamRowSerializer(serializers.Serializer):
    team_id = serializers.CharField()
    developers = serializers.IntegerField()
    sessions = serializers.IntegerField()
    requests = serializers.IntegerField()
    cost = MetricSerializer(help_text="Metered spend only; excludes seat-covered usage.")
    seat_covered_cost = MetricSerializer(
        required=False,
        help_text="Usage a subscription seat already paid for. Priced for "
        "comparison; adding it to `cost` yields a total matching no invoice.",
    )
    direct_cost = MetricSerializer(required=False)
    shared_cost = MetricSerializer(required=False)
    shared_method = serializers.CharField(allow_null=True, required=False)
    input_tokens = MetricSerializer()
    output_tokens = MetricSerializer()


class DeveloperRowSerializer(serializers.Serializer):
    developer_id = serializers.CharField()
    user_email = serializers.CharField()
    avatar_url = serializers.CharField(
        allow_blank=True,
        help_text="Portrait path, or empty when the UI should fall back to initials.",
    )
    team_id = serializers.CharField()
    sessions = serializers.IntegerField()
    requests = serializers.IntegerField()
    cost = MetricSerializer(help_text="Metered spend only; excludes seat-covered usage.")
    seat_covered_cost = MetricSerializer(required=False)
    vendor_cost = MetricSerializer(
        required=False,
        help_text="The vendor's own figure, for reconciliation. Never displayed "
        "as the cost; our derived number is a floor where a cache write's "
        "duration is unreported, so the gap between the two is meaningful.",
    )
    input_tokens = MetricSerializer()
    output_tokens = MetricSerializer()
    cache_read_tokens = MetricSerializer()


class AiUseSerializer(serializers.Serializer):
    """Why we believe an agent was involved, not just whether.

    A list because the signals are independent and more are coming; a reader who
    cannot see which one fired cannot tell a measured PR from a marked one.
    """

    used = serializers.BooleanField()
    signals = serializers.ListField(child=serializers.CharField())
    labels = serializers.ListField(child=serializers.CharField())


class PullRequestRowSerializer(serializers.Serializer):
    pr_number = serializers.IntegerField()
    repo_key = serializers.CharField()
    title = serializers.CharField()
    branch = serializers.CharField()
    state = serializers.ChoiceField(choices=["open", "merged", "closed"])
    opened_at = serializers.DateTimeField()
    merged_at = serializers.DateTimeField(allow_null=True)
    additions = serializers.IntegerField()
    deletions = serializers.IntegerField()
    changed_files = serializers.IntegerField()
    ai = AiUseSerializer()
    sessions = serializers.IntegerField()
    developers = serializers.IntegerField()
    last_activity = serializers.DateTimeField(allow_null=True)
    cost = MetricSerializer()
    input_tokens = MetricSerializer()
    output_tokens = MetricSerializer()


class OverviewSerializer(serializers.Serializer):
    coverage = CoverageSerializer()
    teams = TeamRowSerializer(many=True)


class DeveloperListSerializer(serializers.Serializer):
    granularity = serializers.ChoiceField(choices=["individual", "team_only"])
    results = DeveloperRowSerializer(many=True)
    suppressed = serializers.BooleanField()
    reason = serializers.CharField(required=False)
    detail = serializers.CharField(required=False)


class TeamListSerializer(serializers.Serializer):
    results = TeamRowSerializer(many=True)
    min_group_size = serializers.IntegerField()


class AgentRowSerializer(serializers.Serializer):
    """The agent-subject row. No `developers`/`sessions` field on purpose --
    a production agent has neither (docs/subject-model.md)."""

    agent_service = serializers.CharField()
    agent_environment = serializers.CharField()
    owning_team = serializers.CharField()
    model = serializers.CharField()
    requests = serializers.IntegerField()
    cost = MetricSerializer()
    vendor_cost = MetricSerializer(
        help_text="LiteLLM's own figure, for reconciliation. Never the displayed cost."
    )
    input_tokens = MetricSerializer()
    output_tokens = MetricSerializer()
    customers = serializers.IntegerField()


class AgentListSerializer(serializers.Serializer):
    results = AgentRowSerializer(many=True)


class PullRequestListSerializer(serializers.Serializer):
    results = PullRequestRowSerializer(many=True)
    coverage = CoverageSerializer()
    total = serializers.IntegerField(help_text="Pull requests matching the window, before paging.")
    offset = serializers.IntegerField()
    limit = serializers.IntegerField()


class ToolAcceptanceRowSerializer(serializers.Serializer):
    tool_name = serializers.CharField()
    accepted = serializers.IntegerField()
    rejected = serializers.IntegerField()
    accept_rate = serializers.FloatField(allow_null=True)


class ToolAcceptanceSerializer(serializers.Serializer):
    results = ToolAcceptanceRowSerializer(many=True)


class CostBucketSerializer(serializers.Serializer):
    bucket_start = serializers.DateField()
    values = serializers.DictField(child=serializers.IntegerField())


class CostOverTimeSerializer(serializers.Serializer):
    granularity = serializers.ChoiceField(choices=["day", "week", "month"])
    group_by = serializers.ChoiceField(choices=["model", "tool", "team", "none"])
    unit = serializers.CharField()
    estimated = serializers.BooleanField()
    series = serializers.ListField(
        child=serializers.CharField(),
        help_text="Ordered; may end with __other__ when the tail was folded.",
    )
    buckets = CostBucketSerializer(many=True)


class RepositoryContributorSerializer(serializers.Serializer):
    developer_id = serializers.CharField()
    user_email = serializers.CharField()
    avatar_url = serializers.CharField(
        allow_blank=True,
        help_text="Portrait path, or empty when the UI should fall back to initials.",
    )


class RepositoryRowSerializer(serializers.Serializer):
    repo_key = serializers.CharField()
    developers = RepositoryContributorSerializer(
        many=True,
        help_text="Biggest spender first, capped. Empty under a team-only policy.",
    )
    developer_count = serializers.IntegerField(
        help_text="Every distinct developer on the repository, not just the ones named above."
    )
    sessions = serializers.IntegerField()
    requests = serializers.IntegerField()
    pull_requests = serializers.IntegerField(
        help_text="Distinct PRs this work reached. Zero means it never became one."
    )
    models = serializers.ListField(child=serializers.CharField())
    cost = MetricSerializer()
    input_tokens = MetricSerializer()
    output_tokens = MetricSerializer()
    cache_read_tokens = MetricSerializer()


class RepositoryListSerializer(serializers.Serializer):
    results = RepositoryRowSerializer(many=True)


class ContributorSerializer(serializers.Serializer):
    developer_id = serializers.CharField()
    user_email = serializers.CharField()
    avatar_url = serializers.CharField(
        allow_blank=True,
        help_text="Portrait path, or empty when the UI should fall back to initials.",
    )
    models = serializers.ListField(child=serializers.CharField())
    requests = serializers.IntegerField()
    billed_cost = MetricSerializer()
    seat_covered_cost = MetricSerializer()
    tokens = MetricSerializer()
    on_seat = serializers.BooleanField()


class AiFileShareSerializer(serializers.Serializer):
    """Files an agent edited against files the change touched.

    Files, not lines: we never collect code content, and the only lines-of-code
    signal any vendor publishes is per developer per day, which cannot be placed
    on a pull request.
    """

    touched_files = serializers.IntegerField()
    changed_files = serializers.IntegerField(allow_null=True)
    share = serializers.FloatField(allow_null=True)
    approximate = serializers.BooleanField()


class AiLineShareSerializer(serializers.Serializer):
    """Lines an agent had a hand in, since we started measuring.

    Per file within a commit, so one assisted line does not make a whole pull
    request "AI written". `since` is the first commit we observed: a repository
    has history we never saw, and counting it as human-written would report a
    flattering figure that really means "we were not here".
    """

    ai_assisted_lines = serializers.IntegerField()
    other_lines = serializers.IntegerField()
    total_lines = serializers.IntegerField()
    share = serializers.FloatField(allow_null=True)
    commits = serializers.IntegerField()
    since = serializers.DateTimeField(allow_null=True)
    approximate = serializers.BooleanField()


class SessionToolCallSerializer(serializers.Serializer):
    name = serializers.CharField()
    tool_ms = serializers.IntegerField()
    success = serializers.BooleanField()


class SessionTimelineEntrySerializer(serializers.Serializer):
    """One step (or, for a flat agent, one request) in a session's timeline."""

    turn = serializers.IntegerField()
    step = serializers.IntegerField()
    model = serializers.CharField(allow_null=True, allow_blank=True)
    provider = serializers.CharField(allow_blank=True)
    llm_ms = serializers.IntegerField()
    ttft_ms = serializers.IntegerField(
        required=False, help_text="Omitted when the agent reports no first-token event."
    )
    tool_calls = SessionToolCallSerializer(many=True)
    tokens = serializers.DictField(child=serializers.IntegerField())
    ts = serializers.DateTimeField(allow_null=True, required=False)


class SessionContextSerializer(serializers.Serializer):
    """Present only when the agent reports a context window at all."""

    window = MetricSerializer()
    pressure_tokens = MetricSerializer()


class SessionPanelSerializer(serializers.Serializer):
    """The stats-strip / context-meter / turn-timeline panel for one session.

    `suppressed` and `reason` are set when the caller may not name this
    session's developer (see `SessionDetailView`): every `Metric` field is
    still present, but zeroed, and `timeline` is empty -- the same "shape
    never changes, values do" convention as the rest of this module.
    """

    session_id = serializers.CharField()
    repo_key = serializers.CharField(allow_null=True)
    branch = serializers.CharField(allow_null=True)
    tool = serializers.CharField()
    models = serializers.ListField(child=serializers.CharField())
    started_at = serializers.DateTimeField(allow_null=True)
    ended_at = serializers.DateTimeField(allow_null=True)
    turns = MetricSerializer()
    steps = MetricSerializer()
    requests = MetricSerializer()
    llm_ms = MetricSerializer()
    ttft_ms = MetricSerializer(required=False, help_text="Omitted when no agent step reports it.")
    decode_ms = MetricSerializer(required=False, help_text="Omitted when no agent step reports it.")
    tool_ms = MetricSerializer()
    tokens = serializers.DictField(child=MetricSerializer())
    context = SessionContextSerializer(
        required=False, help_text="Omitted when the agent never reports a context window."
    )
    timeline = SessionTimelineEntrySerializer(many=True)
    suppressed = serializers.BooleanField()
    reason = serializers.CharField(required=False)


class SessionRowSerializer(serializers.Serializer):
    """One row of `GET /sessions`. See `SessionListSerializer` for the envelope."""

    session_id = serializers.CharField()
    tool = serializers.CharField()
    developer_id = serializers.CharField()
    started_at = serializers.DateTimeField()
    ended_at = serializers.DateTimeField()
    models = serializers.ListField(child=serializers.CharField())
    requests = MetricSerializer()
    tokens_total = MetricSerializer()
    cost_usd_derived_micros = MetricSerializer()


class SessionListSerializer(serializers.Serializer):
    """`suppressed`/`reason` mirror `SessionPanelSerializer`: the shape never
    changes, only whether `sessions` is populated -- see `SessionListView`.
    """

    sessions = SessionRowSerializer(many=True)
    suppressed = serializers.BooleanField()
    reason = serializers.CharField(required=False)


class CloseCheckSerializer(serializers.Serializer):
    """What closing a period would do -- see `attribution.close.CloseCheck`.

    Plain ints/bools rather than `Metric` envelopes: this is a guard's diagnostic
    about a period that has not been signed off, not a figure anyone reports --
    the number a CFO reads is `PeriodRowSerializer.ledger_total_micros`, once a
    close exists to attach it to.
    """

    open_intervals = serializers.IntegerField()
    late_sessions = serializers.IntegerField()
    already_closed = serializers.BooleanField()
    ledger_preview_micros = serializers.IntegerField()


class NextClosableSerializer(serializers.Serializer):
    period = serializers.CharField(help_text="YYYY-MM.")
    check = CloseCheckSerializer()


class PeriodRowSerializer(serializers.Serializer):
    period = serializers.CharField(help_text="YYYY-MM.")
    closed_at = serializers.DateTimeField()
    closed_by = serializers.CharField(allow_null=True)
    ruleset_version = serializers.IntegerField()
    row_count = serializers.IntegerField()
    cost_usd_derived_micros = MetricSerializer(help_text="What was signed off.")
    ledger_total_micros = MetricSerializer(
        help_text="The signed total plus every restatement since -- the period as it stands now."
    )
    restatements = serializers.IntegerField()


class PeriodListSerializer(serializers.Serializer):
    periods = PeriodRowSerializer(many=True)
    next_closable = NextClosableSerializer()


class PeriodCloseRequestSerializer(serializers.Serializer):
    dry_run = serializers.BooleanField(default=False)
    force = serializers.BooleanField(default=False)


class AttributionRuleRowSerializer(serializers.Serializer):
    position = serializers.IntegerField()
    method = serializers.CharField()
    grade = serializers.CharField()
    confidence = serializers.FloatField()


class AttributionRuleSetSerializer(serializers.Serializer):
    version = serializers.IntegerField()
    effective_from = serializers.DateTimeField()
    note = serializers.CharField()
    rules = AttributionRuleRowSerializer(many=True)


class SubjectDetailSerializer(serializers.Serializer):
    repo_key = serializers.CharField()
    pr_number = serializers.IntegerField(allow_null=True)
    contributors = ContributorSerializer(many=True)
    models = serializers.ListField(child=serializers.CharField())
    billed_cost = MetricSerializer(help_text="Money that was actually invoiced.")
    seat_covered_cost = MetricSerializer(
        help_text="What the same work would have cost at API rates. The saving "
        "when everyone involved is on a subscription seat."
    )
    everyone_on_seats = serializers.BooleanField()
    tokens = serializers.DictField(child=MetricSerializer())
    requests = serializers.IntegerField()
    ai_files = AiFileShareSerializer()
    ai_lines = AiLineShareSerializer()


class SpendFlowNodeSerializer(serializers.Serializer):
    id = serializers.CharField(help_text="`<kind>:<name>`, unique across the whole flow.")
    kind = serializers.CharField()
    label = serializers.CharField()
    cost_usd_micros = serializers.IntegerField()


class SpendFlowLinkSerializer(serializers.Serializer):
    source = serializers.CharField(help_text="A node id from the same flow's `nodes`.")
    target = serializers.CharField(help_text="A node id from the same flow's `nodes`.")
    cost_usd_micros = serializers.IntegerField()


class SpendFlowGraphSerializer(serializers.Serializer):
    nodes = SpendFlowNodeSerializer(many=True)
    links = SpendFlowLinkSerializer(many=True)


class SpendFlowModeSerializer(SpendFlowGraphSerializer):
    """One suppressible mode of the person block -- see `Scope.individuals_allowed`."""

    suppressed = serializers.BooleanField()
    reason = serializers.CharField(required=False)
    detail = serializers.CharField(required=False)


class SpendFlowPersonSerializer(serializers.Serializer):
    model_repo = SpendFlowModeSerializer()
    developer_repo = SpendFlowModeSerializer()


class SpendFlowAgentSerializer(serializers.Serializer):
    """No `suppressed` field anywhere in this block: agent spend is not
    personal data and carries no privacy floor (docs/subject-model.md)."""

    service_model = SpendFlowGraphSerializer()
    service_repo = SpendFlowGraphSerializer()


class SpendFlowWindowSerializer(serializers.Serializer):
    start = serializers.DateField()
    end = serializers.DateField()


class SpendFlowSerializer(serializers.Serializer):
    unit = serializers.CharField()
    estimated = serializers.BooleanField()
    window = SpendFlowWindowSerializer()
    person = SpendFlowPersonSerializer()
    agent = SpendFlowAgentSerializer()


class ModelCompareRowSerializer(serializers.Serializer):
    """One model's spend and behaviour over the window. Model grain only --
    see `analytics.queries.model_compare`'s docstring for why there is no
    per-developer breakdown here."""

    model = serializers.CharField(help_text="`__other__` folds every model below `min_requests`.")
    requests = MetricSerializer()
    sessions = MetricSerializer()
    cost = MetricSerializer()
    cost_per_session = MetricSerializer()
    input_tokens = MetricSerializer()
    output_tokens = MetricSerializer()
    cache_hit_rate = RatioMetricSerializer(
        help_text="cache_read / (cache_read + input), 0-1. Excludes cache writes."
    )
    tool_calls_per_session = MetricSerializer()
    tool_failure_rate = RatioMetricSerializer(
        help_text="Real tool_result outcomes, not accept/reject decisions -- "
        "see agg_session_tool_call, migration 0022."
    )
    edited_lines = MetricSerializer(
        help_text="Null when this tenant does not collect line-edit ranges."
    )
    cost_per_edited_line = MetricSerializer(help_text="Null alongside edited_lines.")
    avg_output_per_request = MetricSerializer()


class ModelCompareSerializer(serializers.Serializer):
    results = ModelCompareRowSerializer(many=True)
    min_requests = serializers.IntegerField(
        help_text="A model must clear this many requests in the window to get its own row."
    )
    folded_models = serializers.IntegerField(
        help_text="How many below-floor models were folded into the __other__ row, if any."
    )
