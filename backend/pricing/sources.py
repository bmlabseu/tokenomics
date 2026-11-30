"""Independent public price books, normalised to our token types and micros.

Three of them, because two is the minimum for agreement and a third is what
lets one of them be wrong without stalling every price. The shipped fixture is
the offline fallback, not a fourth vote: it is hand-verified against Anthropic's
published rates and is what the reconciler falls back to when no network source
answers.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path

import httpx

from connectors import retry
from pricing.models import TokenType

logger = logging.getLogger(__name__)

LITELLM_URL = (
    "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json"
)
MODELS_DEV_URL = "https://models.dev/api.json"
OPENROUTER_URL = "https://openrouter.ai/api/v1/models"

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "anthropic_prices.json"

TIMEOUT = 30.0

# A price book is per token, per million tokens, or a decimal string. All three
# land here as USD micros per million tokens.
_PER_MILLION = Decimal(1_000_000)
_MICROS = Decimal(1_000_000)

Key = tuple[str, str, str]  # provider, model, token_type


@dataclass(frozen=True)
class PriceBook:
    source: str
    url: str
    prices: dict[Key, int] = field(default_factory=dict)

    def __len__(self) -> int:
        return len(self.prices)


# Each source names a vendor its own way, and the reconciler needs two sources
# to agree before it will write a price. Without this map litellm's "gemini"
# and openrouter's "mistralai" never line up with our keys, so Mistral,
# Moonshot and Gemini could never reach agreement and silently stayed on the
# shipped fixture forever.
#
# Deliberately only direct-vendor aliases. A hosting platform is NOT mapped
# onto the vendor: bedrock and vertex publish their own rates, with regional
# premiums the first-party API does not have, so folding them together would
# manufacture agreement on a number that is wrong for both.
PROVIDER_ALIASES = {
    "gemini": "google",
    "mistralai": "mistral",
    "moonshotai": "moonshot",
    "moonshotai-cn": "moonshot",
    "text-completion-openai": "openai",
}


def canonical_provider(name: str) -> str | None:
    """Our key for a source's provider name, or None to skip the entry.

    OpenRouter prefixes a `~` to its own re-listings of a vendor's models; they
    quote the same prices and would count as a second agreeing source for what
    is really one opinion.
    """
    if not name or name.startswith("~"):
        return None
    return PROVIDER_ALIASES.get(name, name)


def _micros_per_million(value, *, per_token: bool) -> int | None:
    """Decimal throughout: 0.30 * 1_000_000 through a binary float is 299999.99."""
    if value is None or isinstance(value, bool):
        return None
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if amount <= 0:
        return None
    if per_token:
        amount *= _PER_MILLION
    return int((amount * _MICROS).to_integral_value(ROUND_HALF_UP))


def _client() -> httpx.Client:
    return httpx.Client(
        timeout=TIMEOUT, follow_redirects=True, headers={"user-agent": "tokenomics"}
    )


def _fetch_json(url: str, client: httpx.Client | None = None) -> dict:
    if client is not None:
        return retry.get(client, url).json()
    with _client() as owned:
        return retry.get(owned, url).json()


# ---------------------------------------------------------------------------
# LiteLLM -- the de-facto community price book. Per-token floats.
# ---------------------------------------------------------------------------

_LITELLM_FIELDS = {
    "input_cost_per_token": TokenType.INPUT,
    "output_cost_per_token": TokenType.OUTPUT,
    "cache_read_input_token_cost": TokenType.CACHE_READ,
    "cache_creation_input_token_cost": TokenType.CACHE_CREATION,
    "cache_creation_input_token_cost_above_1hr": TokenType.CACHE_CREATION_1H,
    "output_cost_per_reasoning_token": TokenType.REASONING,
}


def parse_litellm(document: dict) -> dict[Key, int]:
    prices: dict[Key, int] = {}
    for model, entry in document.items():
        if not isinstance(entry, dict):
            continue
        provider = canonical_provider(entry.get("litellm_provider") or "")
        if not provider or "/" in model:
            continue
        for field_name, token_type in _LITELLM_FIELDS.items():
            micros = _micros_per_million(entry.get(field_name), per_token=True)
            if micros is not None:
                prices[(provider, model, str(token_type))] = micros
    return prices


def fetch_litellm(client: httpx.Client | None = None) -> PriceBook:
    return PriceBook("litellm", LITELLM_URL, parse_litellm(_fetch_json(LITELLM_URL, client)))


# ---------------------------------------------------------------------------
# models.dev -- USD per million tokens, already in our unit.
# ---------------------------------------------------------------------------

_MODELS_DEV_FIELDS = {
    "input": TokenType.INPUT,
    "output": TokenType.OUTPUT,
    "cache_read": TokenType.CACHE_READ,
    "cache_write": TokenType.CACHE_CREATION,
    "reasoning": TokenType.REASONING,
}


def parse_models_dev(document: dict) -> dict[Key, int]:
    prices: dict[Key, int] = {}
    for raw_provider, entry in document.items():
        if not isinstance(entry, dict):
            continue
        provider = canonical_provider(raw_provider)
        if not provider:
            continue
        for model, spec in (entry.get("models") or {}).items():
            cost = (spec or {}).get("cost") or {}
            for field_name, token_type in _MODELS_DEV_FIELDS.items():
                micros = _micros_per_million(cost.get(field_name), per_token=False)
                if micros is not None:
                    prices[(provider, model, str(token_type))] = micros
    return prices


def fetch_models_dev(client: httpx.Client | None = None) -> PriceBook:
    return PriceBook(
        "models.dev", MODELS_DEV_URL, parse_models_dev(_fetch_json(MODELS_DEV_URL, client))
    )


# ---------------------------------------------------------------------------
# OpenRouter -- per-token decimal strings, provider-prefixed dotted ids.
# ---------------------------------------------------------------------------

_OPENROUTER_FIELDS = {
    "prompt": TokenType.INPUT,
    "completion": TokenType.OUTPUT,
    "input_cache_read": TokenType.CACHE_READ,
    "input_cache_write": TokenType.CACHE_CREATION,
    "input_cache_write_1h": TokenType.CACHE_CREATION_1H,
    "internal_reasoning": TokenType.REASONING,
}


def normalise_openrouter_id(model_id: str) -> tuple[str, str] | None:
    """`anthropic/claude-opus-4.5` -> `(anthropic, claude-opus-4-5)`.

    Variant suffixes are dropped rather than normalised: `:batch` and `:free`
    are the same model at a different rate, and letting them collide with the
    standard listing would halve the price two sources then "agree" on.
    """
    if ":" in model_id or "/" not in model_id:
        return None
    provider, _, name = model_id.partition("/")
    canonical = canonical_provider(provider)
    if not canonical:
        return None
    # Dotted version numbers only; other dots would be part of a vendor's name.
    return canonical, name.replace(".", "-")


def parse_openrouter(document: dict) -> dict[Key, int]:
    prices: dict[Key, int] = {}
    for entry in document.get("data") or []:
        parts = normalise_openrouter_id(entry.get("id") or "")
        if not parts:
            continue
        provider, model = parts
        pricing = entry.get("pricing") or {}
        for field_name, token_type in _OPENROUTER_FIELDS.items():
            micros = _micros_per_million(pricing.get(field_name), per_token=True)
            if micros is not None:
                prices[(provider, model, str(token_type))] = micros
    return prices


def fetch_openrouter(client: httpx.Client | None = None) -> PriceBook:
    return PriceBook(
        "openrouter", OPENROUTER_URL, parse_openrouter(_fetch_json(OPENROUTER_URL, client))
    )


# ---------------------------------------------------------------------------
# Offline fallback
# ---------------------------------------------------------------------------


def parse_fixture(document: dict) -> dict[Key, int]:
    provider = document["provider"]
    valid = set(TokenType.values)
    prices: dict[Key, int] = {}
    for entry in document["prices"]:
        for token_type, usd in entry["usd_per_million_tokens"].items():
            if token_type not in valid:
                continue
            micros = _micros_per_million(usd, per_token=False)
            if micros is not None:
                prices[(provider, entry["model"], token_type)] = micros
    return prices


def load_fixture(path: Path | None = None) -> PriceBook:
    path = path or FIXTURE
    return PriceBook("fixture", str(path), parse_fixture(json.loads(path.read_text())))


FETCHERS = {
    "litellm": fetch_litellm,
    "models.dev": fetch_models_dev,
    "openrouter": fetch_openrouter,
}


def fetch_all(names: list[str] | None = None) -> tuple[list[PriceBook], dict[str, str]]:
    """Every reachable price book, plus why the others were not.

    One source being down must not stop the other two agreeing, so a failure is
    reported and skipped rather than raised.
    """
    books: list[PriceBook] = []
    failures: dict[str, str] = {}
    with _client() as client:
        for name in names or list(FETCHERS):
            try:
                books.append(FETCHERS[name](client))
            except Exception as exc:
                logger.warning("Price source %s unavailable: %s", name, exc)
                failures[name] = str(exc)
    return books, failures


__all__ = [
    "FETCHERS",
    "FIXTURE",
    "PriceBook",
    "fetch_all",
    "load_fixture",
    "normalise_openrouter_id",
    "parse_fixture",
    "parse_litellm",
    "parse_models_dev",
    "parse_openrouter",
]
