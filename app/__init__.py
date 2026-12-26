"""PRGuard: autonomous, sandboxed pull-request review and self-healing CI agent.

Importing anything in this package must have no side effects: no database or Redis
connection, no Docker call, no secret read, no background task. Processes wire their
own resources in an explicit lifespan or startup hook.
"""
