"""Typed persistence operations and transactions.

Boundary: all SQL and every persistence invariant, kept out of routes, worker and graph
nodes. Provides atomic job-plus-outbox creation, delivery-id lookup, guarded job state
transitions that raise on an illegal move, supersession of open jobs for a pull request,
audit append, and outbox claim and dispatch marking using SELECT ... FOR UPDATE SKIP
LOCKED with per-event backoff.
"""
