"""Liveness and readiness endpoints.

Boundary: bounded dependency checks for container health probes. Readiness verifies
PostgreSQL only, because that is the acceptance dependency; gating ingress on Redis would
recreate exactly the outage the transactional outbox exists to survive, and the API process
deliberately has no Docker socket. The worker reports its own health separately.
"""
