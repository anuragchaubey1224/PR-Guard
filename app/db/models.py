"""SQLAlchemy models, constraints and indexes.

Boundary: schema definition. PostgreSQL is the source of truth for accepted work, so the
invariants live here as constraints rather than as application care:

* `delivery_id` is unique and is the only uniqueness constraint; it is the idempotency key.
* `(repository, pr_number, head_sha)` is a non-unique index: a force-push can resend a SHA,
  two pull requests can share one, and a failed job must stay re-runnable.
* Overlapping work for one pull request is suppressed by superseding earlier non-terminal
  jobs, not by a constraint.

Tables: pr_jobs, outbox_events, patch_attempts, sandbox_runs, agent_runs, audit_events,
pr_reports. Text columns are bounded because disk is a budget on the target host.
"""
