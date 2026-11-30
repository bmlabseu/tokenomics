"""Mounted under `orgs/<slug>/recommendations/`."""

from django.urls import path

from recommendations import views

urlpatterns = [
    path("", views.RecommendationListView.as_view(), name="recommendations"),
    path(
        "<int:recommendation_id>/status",
        views.RecommendationStatusView.as_view(),
        name="recommendation-status",
    ),
    path(
        "<int:recommendation_id>/test",
        views.RecommendationTestView.as_view(),
        name="recommendation-test",
    ),
]
