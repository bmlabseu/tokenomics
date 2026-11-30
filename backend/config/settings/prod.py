"""Production settings.

Deliberately boring: the same containers run behind nginx on a Hetzner VM or on
ECS. Nothing here is cloud-specific.
"""

from .base import *

DEBUG = False

SECURE_SSL_REDIRECT = True
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
SECURE_HSTS_SECONDS = 31_536_000
SECURE_HSTS_INCLUDE_SUBDOMAINS = True
SECURE_HSTS_PRELOAD = True
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = "same-origin"
X_FRAME_OPTIONS = "DENY"

SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True

# DRF's throttle uses REMOTE_ADDR unless told how many proxies sit in front.
# Get this wrong and every user behind one corporate NAT shares a bucket.
NUM_PROXIES = env.int("NUM_PROXIES", default=1)

# --------------------------------------------------------------------------
# Mail
# --------------------------------------------------------------------------
# dev.py and test.py both override EMAIL_BACKEND to console/locmem, which is
# exactly backwards for what needs testing: ACCOUNT_EMAIL_VERIFICATION is
# "mandatory" in base.py, so this is the one environment that actually has to
# deliver mail, and until now it was the one environment with no backend
# configured at all -- meaning it would have silently used Django's own
# console-adjacent fallback (no fallback at all; SMTP to localhost:25) the
# first time signup or an invitation tried to send.
#
# Plain SMTP, not a vendor SDK: this project's own rule is no cloud-specific
# SDKs in the application layer, and every transactional-mail provider worth
# using (Postmark, SES, Mailgun, a real mail server) speaks SMTP.
EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
EMAIL_HOST = env("EMAIL_HOST", default="")
EMAIL_PORT = env.int("EMAIL_PORT", default=587)
EMAIL_HOST_USER = env("EMAIL_HOST_USER", default="")
EMAIL_HOST_PASSWORD = env("EMAIL_HOST_PASSWORD", default="")
EMAIL_USE_TLS = env.bool("EMAIL_USE_TLS", default=True)
