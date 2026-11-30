"""Endpoints under /api/v1/ that are not scoped to one tenant.

`/api/v1/me` answers "which organisations am I in", so it cannot live under an
organisation. Invitation acceptance is the step that creates the membership,
so it cannot either.
"""

from django.urls import path

from onboarding import views

urlpatterns = [
    path("me", views.MeView.as_view(), name="me"),
    path("invitations/accept", views.AcceptInvitationView.as_view(), name="invitation-accept"),
]
