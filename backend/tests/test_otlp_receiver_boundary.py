"""The OTLP receiver's size and decompression boundary.

These pin the two failure modes that lose data or buy memory with one request:
oversized bodies must be rejected before they are buffered, and decompression
must be bounded without silently truncating. A body that arrives as a normal
200 while its bytes were dropped is the exact "green but empty" failure the
receiver exists to avoid.
"""

from __future__ import annotations

import gzip
import zlib

import pytest
from django.http import HttpHeaders, HttpRequest

from otlp.views import MAX_BODY_BYTES, MAX_DECOMPRESSED_BYTES, _decompress, _read_body


def _request(data: bytes, *, encoding: str = "", length: str | None = None) -> HttpRequest:
    request = HttpRequest()
    request._stream = __import__("io").BytesIO(data)
    headers = {}
    if encoding:
        headers["HTTP_CONTENT_ENCODING"] = encoding
    # HttpHeaders parses environ-style keys with the HTTP_ prefix.
    headers["CONTENT_LENGTH"] = length if length is not None else str(len(data))
    request.headers = HttpHeaders(headers)
    return request


def test_plain_body_round_trips():
    payload = b'{"resourceLogs":[]}'
    assert _read_body(_request(payload)) == payload


def test_oversized_body_rejected_from_content_length():
    # A 4 GB body, never read: the length check refuses it before the stream.
    assert _read_body(_request(b"", length=str(MAX_BODY_BYTES + 1))) is None


def test_oversized_body_rejected_after_reading_one_past():
    # No trustworthy Content-Length (chunked encoding): read one byte past the
    # ceiling and refuse. The stream is small here, but the read is what bounds
    # a real client.
    assert _read_body(_request(b"x" * (MAX_BODY_BYTES + 1), length=None)) is None


def test_gzip_round_trips():
    payload = b'{"resourceLogs":[]}'
    compressed = gzip.compress(payload)
    assert _read_body(_request(compressed, encoding="gzip")) == payload


def test_zlib_wrapped_deflate_round_trips():
    payload = b'{"resourceLogs":[]}'
    compressed = zlib.compress(payload)
    assert _read_body(_request(compressed, encoding="deflate")) == payload


def test_raw_deflate_round_trips():
    # RFC 7230 says zlib-wrapped, but raw deflate is what some exporters send.
    payload = b'{"resourceLogs":[]}'
    compressor = zlib.compressobj(wbits=-15)
    compressed = compressor.compress(payload) + compressor.flush()
    assert _read_body(_request(compressed, encoding="deflate")) == payload


def test_decompression_bomb_is_rejected():
    # A small compressed body that expands far past the decompression ceiling.
    payload = b"x" * (MAX_DECOMPRESSED_BYTES + 1)
    compressed = gzip.compress(payload)
    assert len(compressed) < MAX_BODY_BYTES
    assert _read_body(_request(compressed, encoding="gzip")) is None


def test_corrupt_body_is_rejected_not_crashed():
    assert _read_body(_request(b"\x1f\x8bnot-a-gzip-stream", encoding="gzip")) is None


def test_decompress_never_truncates_silently():
    # Exactly at the limit is valid; one byte past is a truncation and refused.
    at_limit = b"x" * MAX_DECOMPRESSED_BYTES
    assert _decompress(gzip.compress(at_limit), "gzip") == at_limit
    assert _decompress(gzip.compress(at_limit + b"y"), "gzip") is None


@pytest.mark.parametrize("length", ["not-a-number", "-1", "0"])
def test_untrustworthy_content_length_falls_through_to_streamed_read(length):
    payload = b'{"resourceLogs":[]}'
    assert _read_body(_request(payload, length=length)) == payload
