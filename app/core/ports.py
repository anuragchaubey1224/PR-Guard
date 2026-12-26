"""Protocols for every external dependency.

Boundary: interface declarations only. This module imports nothing from third-party
packages and nothing from the rest of the application, so a consumer can depend on an
interface without pulling in its implementation -- an agent node asking for a sandbox must
not drag the Docker client into the import graph, and the API must not import either.

Each port has exactly one real implementation and one fake used by tests:

    JobQueue                 arq.ArqRedis
    SandboxRunner            app/sandbox/docker_runner.py
    DependencyMaterializer   app/sandbox/deps.py
    LLMClient                app/agent/llm_client.py
    GitHubGateway            app/services/github_client.py
    SourceFetcher            app/services/git_checkout.py
    Clock                    standard library wrapper
"""

from typing import Protocol


class JobQueue(Protocol):
    """Somewhere to put a job id so a worker picks it up.

    Narrowed to the one call the dispatcher makes. ARQ's own client satisfies it, and a fake
    that records enqueues satisfies it too, which is what lets the dispatcher be tested
    without Redis.

    `job_id` is the queue-level identity: enqueuing the same one twice while the first is
    still known collapses to a single job. It is a cheap second line of defence, not the
    first -- the unique delivery id in the database is what actually makes a redelivery one
    job -- and it is why the worker must still tolerate being handed the same job twice.
    """

    async def enqueue_job(
        self, function: str, *args: object, _job_id: str | None = None
    ) -> object | None:
        """Queue `function` with `args`, or return `None` if `_job_id` is already queued."""
        ...
