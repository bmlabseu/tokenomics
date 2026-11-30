"""Root URL configuration.

Two distinct surfaces with different shapes and different auth:

  /v1/{logs,metrics,traces}   OTLP receiver. Plain async Django views, bearer
                              ingest key, binary protobuf. Mounted at the root
                              because an OTLP exporter appends these paths to
                              OTEL_EXPORTER_OTLP_ENDPOINT.
  /api/v1/...                 The product API. DRF, session cookies, JSON.
"""

from django.contrib import admin
from django.urls import include, path
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerView

from common import health, metrics

urlpatterns = [
    # Highest-traffic surface first -- Django resolves in order.
    path("", include("otlp.urls")),
    path("api/v1/ingest/", include("ingest.urls")),
    path("api/v1/webhooks/", include("vcs.webhooks.urls")),
    path("api/v1/auth/", include("accounts.urls")),
    path("api/v1/orgs/<slug:tenant_slug>/", include("analytics.urls")),
    path("api/v1/orgs/<slug:tenant_slug>/", include("focus.urls")),
    path("api/v1/orgs/<slug:tenant_slug>/settings/", include("tenants.urls")),
    path("api/v1/orgs/<slug:tenant_slug>/settings/", include("vcs.urls")),
    path("api/v1/orgs/<slug:tenant_slug>/settings/audit", include("audit.urls")),
    path(
        "api/v1/orgs/<slug:tenant_slug>/settings/notifications/",
        include("notifications.urls"),
    ),
    # Shares the "settings/" prefix with tenants.urls and vcs.urls above --
    # pricing.urls supplies its own "vendor-plans" leaf, so this is not a
    # second competing mount for the same path space.
    path("api/v1/orgs/<slug:tenant_slug>/settings/", include("pricing.urls")),
    path(
        "api/v1/orgs/<slug:tenant_slug>/recommendations/",
        include("recommendations.urls"),
    ),
    path("api/v1/orgs/<slug:tenant_slug>/", include("billing.urls")),
    path("api/v1/orgs/<slug:tenant_slug>/", include("tenants.me_urls")),
    # GitHub/GitLab call these directly from their own install/authorise
    # screens; there is no tenant slug in the URL for them to carry (see
    # vcs.callback_urls's module docstring).
    path("api/v1/vcs/", include("vcs.callback_urls")),
    path("api/v1/orgs/<slug:tenant_slug>/", include("connectors.urls")),
    path("api/v1/orgs/<slug:tenant_slug>/", include("quota.urls")),
    path("api/v1/orgs/<slug:tenant_slug>/identity/", include("identity.urls")),
    path("api/v1/orgs/<slug:tenant_slug>/onboarding/", include("onboarding.urls")),
    # /api/v1/me and invitation acceptance: not scoped to one tenant, because
    # they answer "which organisations am I in" and "let me into one".
    path("api/v1/", include("onboarding.root_urls")),
    path("api/v1/health", health.live, name="health-live"),
    path("api/v1/health/ready", health.ready, name="health-ready"),
    # Prometheus text, not an API response -- deliberately outside /api/v1/ so
    # it never enters drf-spectacular's schema and nginx's /api/ proxy does
    # not expose it publicly by default (see web/nginx.conf and
    # common.metrics.metrics_view's docstring).
    path("metrics", metrics.metrics_view, name="metrics"),
    path("api/v1/schema/", SpectacularAPIView.as_view(), name="schema"),
    path("api/v1/docs/", SpectacularSwaggerView.as_view(url_name="schema")),
    # Only the social-login round trip is served by allauth. Its HTML password
    # login and signup views would bypass accounts.views.LoginView's realm
    # check (SSO-required tenants) and SignupView's tenant provisioning, so
    # they are not mounted; the JSON API under /api/v1/auth is the only front
    # door. A route-inventory test pins this list against allauth upgrades.
    path("accounts/", include("allauth.socialaccount.providers.google.urls")),
    path("accounts/", include("allauth.socialaccount.providers.microsoft.urls")),
    path("admin/", admin.site.urls),
]

# Plugin routes are mounted under /api/v1/x/ so a plugin can never shadow a core
# endpoint, and so anyone reading an access log can tell the two apart instantly.
from plugins import iter_plugin_configs  # noqa: E402

for _config in iter_plugin_configs():
    if _config.urlconf and _config.base_url:
        urlpatterns.append(path(f"api/v1/x/{_config.base_url}/", include(_config.urlconf)))
