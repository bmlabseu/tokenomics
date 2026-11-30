"""Backoff for vendor HTTP calls."""

from __future__ import annotations

import logging
import random
import time

import httpx

logger = logging.getLogger(__name__)

RETRY_STATUS = frozenset({429, 500, 502, 503, 504})
MAX_ATTEMPTS = 5
BASE_DELAY = 1.0
MAX_DELAY = 60.0


class ConnectorError(Exception):
    """A vendor call failed in a way the caller must decide about."""


class AuthFailed(ConnectorError):
    """401/403: wrong key type, wrong scope, or the wrong API for this plan."""


class NotEntitled(ConnectorError):
    """404 on an endpoint that exists: the org's plan does not include it."""


def get(client: httpx.Client, url: str, **kwargs) -> httpx.Response:
    """GET with backoff on 429 and 5xx. 4xx other than 429 is raised immediately."""
    last: Exception | None = None

    for attempt in range(MAX_ATTEMPTS):
        try:
            response = client.get(url, **kwargs)
        except httpx.TransportError as exc:
            last = exc
        else:
            if response.status_code not in RETRY_STATUS:
                return response
            last = httpx.HTTPStatusError(
                f"{response.status_code} from {url}", request=response.request, response=response
            )
            if attempt == MAX_ATTEMPTS - 1:
                break
            _sleep(attempt, response.headers.get("retry-after"))
            continue

        if attempt == MAX_ATTEMPTS - 1:
            break
        _sleep(attempt, None)

    raise ConnectorError(f"{url} failed after {MAX_ATTEMPTS} attempts: {last}") from last


def _sleep(attempt: int, retry_after: str | None) -> None:
    if retry_after:
        try:
            time.sleep(min(float(retry_after), MAX_DELAY))
            return
        except ValueError:
            # Retry-After may be an HTTP date; fall through to the backoff.
            pass
    # Jitter, so a fleet of workers retrying the same org does not resynchronise.
    delay = min(BASE_DELAY * 2**attempt, MAX_DELAY)
    time.sleep(delay * (0.5 + random.random() / 2))  # noqa: S311 -- jitter, not crypto
