"""The only module that talks to the Docker Engine.

Boundary: the narrow trusted interface that executes untrusted code. Creates a fresh
container per run with the full control set -- no network, memory and swap capped to the
same value so a sandbox cannot escape into host swap, bounded CPU and pid count, read-only
root, a bounded noexec tmpfs, all capabilities dropped, no new privileges -- labels it for
the janitor, captures output under byte and line caps with redaction applied at capture
time, enforces a wall-clock timeout, and force-removes the container in `finally`.

The Docker socket is never exposed inside a sandbox and secrets are never mounted or
injected. The Docker client is synchronous, so every call here must be driven off the event
loop and behind the worker's global one-container semaphore.
"""
