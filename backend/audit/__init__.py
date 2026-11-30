"""Append-only audit events for privileged actions.

The substrate for "show me every time X was changed, and by whom" -- the
first question a DPA, works council or SOC 2 auditor asks. Every privileged
write in core calls `audit.record` after it succeeds; see `audit.record` for
the write helper and the action vocabulary.
"""
