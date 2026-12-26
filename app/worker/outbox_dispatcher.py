"""Moves committed outbox events into the ARQ queue.

Boundary: dispatch only, as an async task inside the worker process rather than a separate
container. Claims pending rows, enqueues the job id keyed by delivery id so a duplicate
collapses to one queued job, marks the event dispatched, and retries with exponential
backoff up to an attempt cap before dead-lettering.

Redis is a dispatch queue, not a durable record: an event that was committed but not yet
enqueued is recovered here, and workers must tolerate duplicate delivery.
"""
