"""Conditional graph routing.

Boundary: the approved control flow, in exactly one place. A passing initial run routes to
review; a deterministic failure routes through bounded analyze, patch and verify; a
verified pass routes to review; exhausted attempts and an unsafe or absent patch route to a
clearly labelled report.

The attempt counter is incremented only when a *validated* patch enters verification, at
most three times. Infrastructure failures follow a separate bounded policy, and a deadline
breach short-circuits to publication.
"""
