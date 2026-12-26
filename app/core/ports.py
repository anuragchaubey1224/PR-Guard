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

import dataclasses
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


@dataclasses.dataclass(frozen=True, slots=True)
class ChangedFile:
    """One file in a pull request, as the review needs to know it.

    `previous_path` is set only for a rename, and is what stops a renamed file being read as
    a deletion plus an unrelated addition.
    """

    path: str
    status: str
    additions: int
    deletions: int
    previous_path: str | None = None


@dataclasses.dataclass(frozen=True, slots=True)
class PullRequestDetails:
    """The pull request's own account of itself.

    Carries `head_sha` even though the job already has one: they can differ, and when they
    do the job is reviewing a revision that has been pushed past. The caller compares them;
    this type only reports what GitHub says.
    """

    number: int
    title: str
    state: str
    draft: bool
    head_sha: str
    base_sha: str
    changed_files: int
    additions: int
    deletions: int


class GitHubGateway(Protocol):
    """Everything the worker needs to read from GitHub about one pull request.

    Deliberately not a wrapper over the whole REST API. Each method answers a question the
    review actually asks, which is what lets a fake satisfy it in a dozen lines and keeps
    the permissions this App requests reviewable by eye.
    """

    async def get_pull_request(self, repository: str, number: int) -> PullRequestDetails:
        """The pull request's metadata, or a policy rejection if it is too large to review."""
        ...

    async def list_changed_files(self, repository: str, number: int) -> tuple[ChangedFile, ...]:
        """Every changed file, following pagination, bounded by the configured file cap."""
        ...

    async def get_diff(self, repository: str, number: int) -> str:
        """The unified diff, refused rather than truncated once it exceeds the byte cap."""
        ...
