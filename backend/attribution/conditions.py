"""Condition trees for attribution rules.

CloudZero's operator set plus source transforms. Every source is multi-valued and
comparison is existential, because the rungs this replaces are set intersections
(a session's commits against a PR's, its touched paths against the PR's diff).
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from functools import lru_cache

Values = tuple[str, ...]
Facts = Mapping[str, Values]


class RuleError(ValueError):
    """A rule that cannot be evaluated. Raised at save time, not at match time."""


LEAF_OPS = frozenset({"equals", "contains", "begins_with", "ends_with", "matches", "has_value"})
GROUP_OPS = frozenset({"and", "or", "not"})

SOURCES = frozenset(
    {"commit_sha", "branch", "repo_key", "path", "actor", "session_id", "in_window"}
)

TRANSFORMS = frozenset({"lower", "normalize", "split"})

# A tenant-authored regex runs against every candidate. Bound the pattern so a
# 4KB backtracking bomb cannot be pasted into a rule.
MAX_PATTERN_LENGTH = 512

# `origin/` too: it is one of the spellings `branch_aliases` widens the query to,
# and the ladder this replaces matched it. Without it the widening is a lie.
_REF_PREFIX = re.compile(r"^refs/(?:heads|tags)/|^refs/remotes/[^/]+/|^origin/")
_SLASHES = re.compile(r"/{2,}")


def _normalize(value: str) -> str:
    value = _REF_PREFIX.sub("", value.strip())
    value = _SLASHES.sub("/", value.removeprefix("./"))
    return value.strip("/")


@lru_cache(maxsize=512)
def _regex(pattern: str) -> re.Pattern[str]:
    try:
        return re.compile(pattern)
    except re.error as exc:
        raise RuleError(f"invalid regex {pattern!r}: {exc}") from exc


def _split(value: str, spec: Mapping) -> Values:
    parts = tuple(part for part in value.split(spec.get("sep", "/")) if part)
    if "index" in spec:
        index = spec["index"]
        return (parts[index],) if -len(parts) <= index < len(parts) else ()
    if "depth" in spec:
        depth = max(1, int(spec["depth"]))
        return (spec.get("sep", "/").join(parts[:depth]),) if parts else ()
    return parts


def apply_transforms(values: Values, specs: Sequence) -> Values:
    for spec in specs:
        name = spec if isinstance(spec, str) else spec.get("name")
        if name == "lower":
            values = tuple(value.lower() for value in values)
        elif name == "normalize":
            values = tuple(_normalize(value) for value in values)
        elif name == "split":
            options = {} if isinstance(spec, str) else spec
            values = tuple(part for value in values for part in _split(value, options))
        else:
            raise RuleError(f"unknown transform {name!r}")
    return values


def _compare(op: str, left: str, right: str) -> bool:
    if op == "equals":
        return left == right
    if op == "contains":
        return right in left
    if op == "begins_with":
        return left.startswith(right)
    if op == "ends_with":
        return left.endswith(right)
    if op == "matches":
        return _regex(right).search(left) is not None
    raise RuleError(f"unknown operator {op!r}")


def _operand(raw, target: Facts, transforms: Sequence) -> Values:
    if isinstance(raw, Mapping):
        if "target" not in raw:
            raise RuleError("a reference operand must name a `target` source")
        return apply_transforms(tuple(target.get(raw["target"], ())), transforms)
    literals = (raw,) if isinstance(raw, str) else tuple(raw)
    # Transforms are applied to the literal too: a rule that lowercases the
    # branch and compares it to "Main" would otherwise never match.
    return apply_transforms(literals, transforms)


def evaluate(node, observed: Facts, target: Facts) -> bool:
    """True when the condition holds for one observation against one target.

    An empty node is always true -- that is how the terminal fallback rule is
    expressed.
    """
    if not node:
        return True

    op = node.get("op")
    if op in GROUP_OPS:
        operands = node.get("of", [])
        if op == "not":
            return not evaluate(operands[0], observed, target)
        results = (evaluate(child, observed, target) for child in operands)
        return all(results) if op == "and" else any(results)

    transforms = node.get("transform", [])
    left = apply_transforms(tuple(observed.get(node["source"], ())), transforms)
    if op == "has_value":
        return any(value != "" for value in left)

    right = _operand(node.get("value"), target, transforms)
    return any(_compare(op, one, other) for one in left for other in right)


def validate(node) -> None:
    if not node:
        return
    if not isinstance(node, Mapping):
        raise RuleError("a condition must be an object")

    op = node.get("op")
    if op in GROUP_OPS:
        operands = node.get("of")
        if not isinstance(operands, Sequence) or not operands:
            raise RuleError(f"`{op}` needs a non-empty `of` list")
        if op == "not" and len(operands) != 1:
            raise RuleError("`not` takes exactly one operand")
        for child in operands:
            validate(child)
        return

    if op not in LEAF_OPS:
        raise RuleError(f"unknown operator {op!r}")
    if node.get("source") not in SOURCES:
        raise RuleError(f"unknown source {node.get('source')!r}")
    for spec in node.get("transform", []):
        name = spec if isinstance(spec, str) else spec.get("name")
        if name not in TRANSFORMS:
            raise RuleError(f"unknown transform {name!r}")

    if op == "has_value":
        return
    raw = node.get("value")
    if isinstance(raw, Mapping):
        if raw.get("target") not in SOURCES:
            raise RuleError(f"unknown target source {raw.get('target')!r}")
        return
    if not isinstance(raw, str | list | tuple):
        raise RuleError(f"`{op}` needs a literal or a target reference")
    if op == "matches":
        for pattern in (raw,) if isinstance(raw, str) else raw:
            if len(pattern) > MAX_PATTERN_LENGTH:
                raise RuleError("regex pattern too long")
            _regex(pattern)
