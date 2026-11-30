"""Analytics endpoints, all tenant-scoped by path."""

from django.urls import path

from analytics import views

urlpatterns = [
    path("overview", views.OverviewView.as_view(), name="overview"),
    path("developers", views.DeveloperListView.as_view(), name="developers"),
    path("teams", views.TeamListView.as_view(), name="teams"),
    path("agents", views.AgentListView.as_view(), name="agents"),
    path("seats", views.SeatListView.as_view(), name="seats"),
    path("pull-requests", views.PullRequestListView.as_view(), name="pull-requests"),
    path("cost-over-time", views.CostOverTimeView.as_view(), name="cost-over-time"),
    path("spend-flow", views.SpendFlowView.as_view(), name="spend-flow"),
    path("model-compare", views.ModelCompareView.as_view(), name="model-compare"),
    path("repositories", views.RepositoryListView.as_view(), name="repositories"),
    # repo_key contains slashes (github.com/owner/name), so it takes the rest of
    # the path rather than a single segment.
    path(
        "repositories/<path:repo_key>",
        views.RepositoryDetailView.as_view(),
        name="repository-detail",
    ),
    path(
        "pull-requests/<int:number>/<path:repo_key>",
        views.PullRequestDetailView.as_view(),
        name="pull-request-detail",
    ),
    path("sessions", views.SessionListView.as_view(), name="session-list"),
    path(
        "sessions/<str:session_id>",
        views.SessionDetailView.as_view(),
        name="session-detail",
    ),
    path("coverage", views.CoverageView.as_view(), name="coverage"),
    path("tool-acceptance", views.ToolAcceptanceView.as_view(), name="tool-acceptance"),
    path("periods", views.PeriodListView.as_view(), name="periods"),
    path(
        "periods/<str:period>/close",
        views.PeriodCloseView.as_view(),
        name="period-close",
    ),
    path(
        "attribution/rules",
        views.AttributionRulesView.as_view(),
        name="attribution-rules",
    ),
]
