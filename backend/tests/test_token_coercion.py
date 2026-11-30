"""Token counts must survive both OTLP number encodings.

OTLP carries a number as int_value or double_value, and the decoder renders
both to strings before they reach enrichment. An exporter that picks
double_value therefore delivers "1500.0", which int() refuses. The old
behaviour returned 0, so every token count was zero, every derived cost was
zero, and nothing failed: the rows landed, the dashboard rendered, and the
totals were simply wrong. That is the exact failure mode CLAUDE.md exists to
prevent, so it gets a test of its own.
"""

from __future__ import annotations

import pytest

from otlp.enrich import _int, token_counts


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("1500", 1500),  # int_value
        ("1500.0", 1500),  # double_value
        ("0.0", 0),
        (1500, 1500),
        (1500.0, 1500),
        (1500.7, 1500),  # truncate, never round a billed count up
        ("", 0),
        (None, 0),
        ("not a number", 0),
    ],
)
def test_int_accepts_both_encodings(raw, expected):
    assert _int(raw) == expected


def test_token_counts_from_double_encoded_attributes():
    counts = token_counts(
        {
            "input_tokens": "1500.0",
            "output_tokens": "400.0",
            "cache_read_tokens": "12000.0",
            "cache_creation_tokens": "0.0",
        }
    )
    assert counts == {
        "input": 1500,
        "output": 400,
        "cache_read": 12000,
        "cache_creation": 0,
        "cache_creation_1h": 0,
        "reasoning": 0,
    }


def test_the_two_encodings_agree():
    """Same request, different exporter, same billed quantity."""
    as_int = token_counts({"input_tokens": "1500", "output_tokens": "400"})
    as_double = token_counts({"input_tokens": "1500.0", "output_tokens": "400.0"})
    assert as_int == as_double
