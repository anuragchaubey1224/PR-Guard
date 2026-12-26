"""GitHub REST access.

Boundary: one place for API permissions, authentication, timeouts and transient-error
handling. Mints and caches short-lived GitHub App installation tokens, reads pull-request
metadata and a bounded diff, and publishes the single PRGuard comment idempotently by
locating it from both its marker and its bot authorship.

PRGuard never commits, pushes, merges or approves: one comment is the entire write surface.
"""
