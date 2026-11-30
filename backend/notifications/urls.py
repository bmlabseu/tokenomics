"""Mounted under `orgs/<slug>/settings/notifications/`."""

from django.urls import path

from notifications import views

urlpatterns = [
    path("targets", views.NotificationTargetListView.as_view(), name="notification-targets"),
    path(
        "targets/<int:target_id>",
        views.NotificationTargetDetailView.as_view(),
        name="notification-target-detail",
    ),
    path("budgets", views.BudgetRuleListView.as_view(), name="budget-rules"),
    path("budgets/<int:rule_id>", views.BudgetRuleDetailView.as_view(), name="budget-rule-detail"),
    path("budgets/<int:rule_id>/test", views.BudgetRuleTestView.as_view(), name="budget-rule-test"),
    path("log", views.NotificationLogView.as_view(), name="notification-log"),
]
