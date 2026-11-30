"""Commercial model, phase 1: plans, subscriptions and the usage meter.

Implements `docs/commercial-model.md`'s recommendations (plan 021's design
spike). Core owns measurement (`BillingMeter`), the plan/subscription records
`quota._limits()` and the read-only billing API read, and the
`FeatureHandler` that answers plan-granted flags. Checkout, invoicing and the
payment-provider webhook are commercial infrastructure and live in the
private overlay -- see `billing.events.apply_subscription_event`, the one
function core exposes for that overlay to call.
"""
