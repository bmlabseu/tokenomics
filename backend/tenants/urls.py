"""Organisation-scoped settings endpoints."""

from django.urls import path

from tenants import views

urlpatterns = [
    path("teams", views.TeamListView.as_view(), name="teams-list"),
    path("members", views.MemberListView.as_view(), name="members-list"),
    path("members/invite", views.InviteMemberView.as_view(), name="members-invite"),
    path("members/invitations", views.InvitationListView.as_view(), name="members-invitations"),
    path(
        "members/invitations/<int:invitation_id>",
        views.InvitationDetailView.as_view(),
        name="members-invitation-detail",
    ),
    path("members/<int:membership_id>", views.MemberDetailView.as_view(), name="members-detail"),
    path("api-keys", views.ApiKeyListView.as_view(), name="api-keys-list"),
    path("api-keys/<int:key_id>", views.ApiKeyDetailView.as_view(), name="api-keys-detail"),
    path("policy", views.PolicyView.as_view(), name="policy"),
    path(
        "developers/<int:developer_id>/reporting",
        views.DeveloperReportingView.as_view(),
        name="developer-reporting",
    ),
    path("me/reporting", views.MyReportingView.as_view(), name="my-reporting"),
    path(
        "developers/<int:developer_id>/erase",
        views.DeveloperEraseView.as_view(),
        name="developer-erase",
    ),
    path(
        "developers/<int:developer_id>/export",
        views.DeveloperExportView.as_view(),
        name="developer-export",
    ),
]
