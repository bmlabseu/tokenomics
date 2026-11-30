"""Weekly digests, budget alerts and outbound webhooks/Slack notifications.

Core, not a plugin: telling a tenant they are over budget is the same kind of
substrate as the audit trail -- open and inspectable, because trust in the
number it fires on is the product's whole pitch. Delivery destinations
(`NotificationTarget`), threshold rules (`BudgetRule`) and the append-only
delivery log (`Notification`) live here; see `notifications.digest` for the
weekly summary content and `notifications.budgets` for threshold evaluation.
"""
