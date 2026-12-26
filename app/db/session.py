"""Async SQLAlchemy engine and session factory lifecycle.

Boundary: resource construction and disposal, shared by the API and worker processes, with
a pool sized for a 1 GB host.
"""
