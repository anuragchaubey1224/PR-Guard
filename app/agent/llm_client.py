"""Async external-model client.

Boundary: all model traffic, behind one provider-agnostic port so the provider is a
configuration change. Enforces a per-call timeout, retries only transient classes, returns
token accounting with every call, and raises a typed terminal error when a per-job or daily
budget is exhausted rather than silently truncating the work.

A provider outage is an infrastructure failure and must never be misread as a test failure.
"""
