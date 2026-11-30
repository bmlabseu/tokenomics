"""Ordered first-match evaluation of a rule set.

The engine owns ordering, conditions and grades. It does not know how to read a
session or a pull request: observation providers are registered by the app that
owns those models, so the rules stay portable and the queries stay where the
indexes are.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime

from attribution.conditions import Facts, RuleError, evaluate
from attribution.models import AttributionRule, AttributionRuleSet


@dataclass(frozen=True)
class Observation:
    """One recorded fact that could tie a subject to a target."""

    key: object
    subject: object
    values: Facts
    # The slice this observation itself covers, already clamped to the rule's
    # window. Used when the rule's window_mode is `observation`.
    window_start: datetime | None = None
    window_end: datetime | None = None
    # The subject's own bounds, used when the window_mode is `session`.
    subject_start: datetime | None = None
    subject_end: datetime | None = None


@dataclass(frozen=True)
class Match:
    subject: object
    rule: AttributionRule
    window_start: datetime
    window_end: datetime


@dataclass
class Registry:
    providers: dict[str, Callable[[object, AttributionRule], Iterable[Observation]]] = field(
        default_factory=dict
    )

    def register(self, observation: str):
        def wrap(fn):
            self.providers[observation] = fn
            return fn

        return wrap


OBSERVERS = Registry()


def _window(rule: AttributionRule, obs: Observation) -> tuple[datetime, datetime] | None:
    if rule.window_mode == AttributionRule.WindowMode.OBSERVATION:
        start, end = obs.window_start, obs.window_end
        # An interval left open by a crashed session can produce an empty
        # intersection with the target window; billing it would be unbounded.
        if start is None or end is None or end <= start:
            return None
        return start, end

    start, end = obs.subject_start, obs.subject_end
    return None if start is None or end is None else (start, end)


def run(
    ruleset: AttributionRuleSet,
    target: Facts,
    context: object,
    *,
    only: str | None = None,
) -> list[Match]:
    """Evaluate the rules in order, keeping the first match per subject.

    A subject that both committed to the target and sat on its branch is one
    match, not two, or its cost would be counted twice.
    """
    best: dict[object, Match] = {}
    for rule in ruleset.ordered_rules():
        if rule.is_terminal:
            # Nothing matched, which is `__unallocated__` -- a bucket in the fact
            # store, not a row to write against the target.
            continue
        if only is not None and rule.observation != only:
            continue
        observe = OBSERVERS.providers.get(rule.observation)
        if observe is None:
            raise RuleError(f"no observation provider registered for {rule.observation!r}")
        for obs in observe(context, rule):
            if obs.key in best:
                continue
            if not evaluate(rule.conditions, obs.values, target):
                continue
            window = _window(rule, obs)
            if window is None:
                continue
            best[obs.key] = Match(obs.subject, rule, *window)
    return list(best.values())


def facts(**pairs: object) -> Mapping[str, tuple[str, ...]]:
    """Normalise a source bundle to tuples of strings, dropping empties."""
    out: dict[str, tuple[str, ...]] = {}
    for name, value in pairs.items():
        if value is None:
            continue
        items = (value,) if isinstance(value, str) else tuple(value)
        out[name] = tuple(str(item) for item in items if item not in (None, ""))
    return out
