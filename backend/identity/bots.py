"""Bot classification for observed identities.

A bot on the person side is not a person: it must never acquire a `User`, and
its spend belongs to the org total but to nobody's name.
"""

from __future__ import annotations

BOT_SUFFIX = "[bot]"

# Logins that are bots without carrying the suffix.
BOT_LOGINS = frozenset(
    {
        "codecov",
        "dependabot",
        "dependabot-preview",
        "github-actions",
        "greenkeeper",
        "imgbot",
        "mergify",
        "renovate",
        "snyk-bot",
        "sonarcloud",
        "web-flow",
    }
)

# Addresses that appear as a commit author when a machine wrote the commit.
BOT_EMAILS = frozenset(
    {
        "actions@github.com",
        "noreply@github.com",
        "noreply@anthropic.com",
        "support@github.com",
    }
)

BOT_EMAIL_DOMAINS = frozenset({"bots.github.com"})


def is_bot_login(login: str) -> bool:
    name = login.strip().lower()
    if not name:
        return False
    return name.endswith(BOT_SUFFIX) or name in BOT_LOGINS or name.endswith("-bot")


def is_bot_email(email: str) -> bool:
    address = email.strip().lower()
    if not address or "@" not in address:
        return False
    if address in BOT_EMAILS:
        return True
    local, _, domain = address.partition("@")
    if domain in BOT_EMAIL_DOMAINS:
        return True
    # GitHub noreply addresses for apps keep the [bot] marker in the local part.
    local = local.split("+", 1)[-1]
    return is_bot_login(local)


def classify(*, login: str = "", email: str = "", api_type: str = "") -> bool:
    """True when the identity is a machine. `api_type` is GitHub's `type` field."""
    if api_type.strip().lower() == "bot":
        return True
    return is_bot_login(login) or is_bot_email(email)


__all__ = ["BOT_EMAILS", "BOT_LOGINS", "classify", "is_bot_email", "is_bot_login"]
