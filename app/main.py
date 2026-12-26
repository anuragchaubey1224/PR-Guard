"""FastAPI application factory and HTTP lifespan.

Boundary: HTTP startup only. Creates the app, registers versioned routers, installs the
correlation-id middleware and exception handlers, and owns engine setup and teardown for
the API process.

The API process must not import worker, agent or Docker code: that is both a layering
rule and a memory budget, and it is asserted by tests/unit/test_import_hygiene.py.
"""
