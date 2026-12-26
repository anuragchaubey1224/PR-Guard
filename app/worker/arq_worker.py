"""ARQ worker settings and process lifecycle.

Boundary: queue adapter configuration and shared-resource ownership. Runs one job at a
time, sets a job timeout above the global per-job deadline rather than relying on the
default, owns the in-process outbox dispatcher task, holds the global semaphore that allows
only one container anywhere at a time, and drains cleanly on shutdown.
"""
