"""Work out which Anthropic API a tenant is actually on.

The two are mutually exclusive by design: an Admin key cannot call the
Analytics API and an Analytics key cannot call the Admin API.
"""

from __future__ import annotations

import logging
from datetime import date, timedelta

from connectors import anthropic_admin, anthropic_enterprise
from connectors.retry import AuthFailed, ConnectorError, NotEntitled
from connectors.secrets import SecretUnavailable, decrypt
from tenants.models import AnthropicConnection, Tenant

logger = logging.getLogger(__name__)

Flavor = AnthropicConnection.Flavor


def detect_connector(tenant: Tenant, *, probe_days: int = 7) -> str:
    """Try Admin, fall back to Enterprise, and record the winner on the tenant."""
    connection = AnthropicConnection.objects.filter(tenant=tenant).first()
    if connection is None:
        return Flavor.UNKNOWN

    reasons: list[str] = []

    if connection.has_admin_key:
        try:
            if anthropic_admin.probe(
                decrypt(connection.admin_key_encrypted),
                tenant_id=tenant.pk,
                days=probe_days,
            ):
                connection.record_flavor(Flavor.ADMIN)
                return Flavor.ADMIN
            # Authenticated but empty. Subscription and OAuth-seat orgs behave
            # exactly like this, and Enterprise Analytics is where their data is.
            reasons.append("admin key returned no data")
        except (AuthFailed, NotEntitled, ConnectorError, SecretUnavailable) as exc:
            reasons.append(f"admin: {exc}")

    if connection.has_analytics_key:
        try:
            end = date.today() - timedelta(days=1)
            anthropic_enterprise.user_cost_report(
                decrypt(connection.analytics_key_encrypted),
                tenant.pk,
                max(end - timedelta(days=probe_days), anthropic_enterprise.DATA_FLOOR),
                end,
            )
            connection.record_flavor(Flavor.ENTERPRISE)
            return Flavor.ENTERPRISE
        except (AuthFailed, NotEntitled, ConnectorError, SecretUnavailable) as exc:
            reasons.append(f"enterprise: {exc}")

    flavor = Flavor.NO_DATA if reasons else Flavor.UNKNOWN
    connection.record_flavor(flavor)
    connection.record_error("; ".join(reasons) or "no credentials configured")
    logger.warning("No working Anthropic connector for %s: %s", tenant.slug, reasons)
    return flavor
