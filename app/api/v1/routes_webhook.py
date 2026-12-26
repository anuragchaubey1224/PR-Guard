"""GitHub webhook ingestion.

Boundary: validate, deduplicate, persist, acknowledge. Reads the raw body once under a size
cap, verifies the signature, filters the event and action, applies the skip policy for
forks, drafts and bot authors, supersedes earlier non-terminal jobs for the same pull
request, then commits the job and its outbox event in one transaction and returns 202.

The durable PostgreSQL commit -- not Redis availability -- is the acceptance boundary. No
test, checkout or model work happens in request execution.
"""
