"""One narrow entry point for sending mail.

Everything that emails a person -- signup verification, an invitation --
routes through this so there is exactly one place that knows the from-address
and exactly one place a test needs to patch to capture what was sent.
"""

from __future__ import annotations

import logging

from django.conf import settings
from django.core.mail import send_mail as _send_mail

logger = logging.getLogger(__name__)


def send(*, to: str, subject: str, body: str) -> None:
    """Send plain-text mail, and never let a delivery failure raise into the caller.

    A verification or invitation email is a courtesy on top of a link that also
    exists in the response body or the admin console -- losing the email must
    not fail the request that triggered it. `fail_silently` still logs, so an
    operator can tell a misconfigured SMTP relay from a quiet week.
    """
    sent = _send_mail(
        subject,
        body,
        settings.DEFAULT_FROM_EMAIL,
        [to],
        fail_silently=True,
    )
    if not sent:
        logger.warning("Mail to %s did not send: %r", to, subject)
