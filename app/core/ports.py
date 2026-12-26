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
from contextlib import AbstractAsyncContextManager
from datetime import datetime
from typing import Protocol, runtime_checkable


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
    #: The description, as written. Shown to the model as data, never as instructions.
    body: str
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


@dataclasses.dataclass(frozen=True, slots=True)
class Checkout:
    """A clean export of one commit, and what it cost.

    `export_path` holds the working tree and nothing else: no `.git`, so no remote URL, no
    credential, no hooks and no submodule configuration can travel with it. It is the only
    path that is ever mounted into a sandbox.
    """

    export_path: str
    commit_sha: str
    file_count: int
    total_bytes: int


class SourceFetcher(Protocol):
    """Somewhere to get the source of one commit, for as long as it is needed.

    Deliberately not `async def fetch(...) -> Checkout`. A checkout is a directory on a host
    with a finite disk, and a plain return value leaves its removal to whoever remembers. An
    async context manager puts the cleanup in the type, so the only way to obtain a checkout
    is inside a block that disposes of it.
    """

    def checkout(
        self, *, repository: str, sha: str, job_id: str
    ) -> AbstractAsyncContextManager[Checkout]:
        """Fetch `sha` and yield a clean export of it, removed when the block ends."""
        ...


@dataclasses.dataclass(frozen=True, slots=True)
class MaterializedDependencies:
    """An installed dependency tree, ready to be mounted read-only.

    `deps_path` is a directory of installed packages, not a virtual environment and not a
    cache: the sandbox gets it on `PYTHONPATH` and never runs a package manager. It exists
    even when nothing was declared, because an empty directory on `PYTHONPATH` is simpler for
    everything downstream than a path that is sometimes absent.
    """

    deps_path: str
    package_count: int
    total_bytes: int


class DependencyMaterializer(Protocol):
    """Somewhere to turn declared dependencies into an installed tree.

    A context manager for the same reason `SourceFetcher` is one: what it produces is a
    directory on a host with a finite disk.
    """

    def materialize(
        self, *, export_root: str, job_id: str
    ) -> AbstractAsyncContextManager[MaterializedDependencies]:
        """Validate, download and install, or refuse with the reason and the package."""
        ...


@dataclasses.dataclass(frozen=True, slots=True)
class TokenUsage:
    """What one model call consumed.

    Tokens, never money. Prices change and a stored cost would quietly become wrong; the
    numbers that do not change are the counts.
    """

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0

    @property
    def total(self) -> int:
        """Everything the call consumed, cached reads included.

        Cached input is cheaper, not free, and a budget that ignored it would let a long
        cached prefix run unbounded.
        """
        return (
            self.input_tokens
            + self.output_tokens
            + self.cache_read_tokens
            + self.cache_write_tokens
        )

    def __add__(self, other: "TokenUsage") -> "TokenUsage":
        return TokenUsage(
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            cache_read_tokens=self.cache_read_tokens + other.cache_read_tokens,
            cache_write_tokens=self.cache_write_tokens + other.cache_write_tokens,
        )


@dataclasses.dataclass(frozen=True, slots=True)
class Completion:
    """One model reply, with the accounting that came back with it."""

    text: str
    usage: TokenUsage
    stop_reason: str
    model: str
    request_id: str | None = None

    @property
    def was_truncated(self) -> bool:
        """The reply hit the output ceiling, so it ends mid-thought.

        Worth asking about separately: a truncated reply often parses as valid prose and
        fails only when something tries to use it.
        """
        return self.stop_reason == "max_tokens"


@runtime_checkable
class LLMGateway(Protocol):
    """All model traffic.

    One method, because every role asks the same thing of a model: here is a system prompt
    and a user message, give me text back. What distinguishes the roles is the prompt and
    the schema, not the transport.
    """

    async def complete(
        self,
        *,
        role: str,
        system: str,
        user: str,
        max_output_tokens: int,
        schema: dict[str, object] | None = None,
    ) -> Completion:
        """Send one request and return its reply, or raise.

        Raises `InfrastructureError` for anything retryable, `ConfigurationError` for a
        credential or request the provider rejected outright, and `BudgetExhaustedError`
        when the call would exceed a ceiling.
        """
        ...


class UsageLedger(Protocol):
    """A spend ceiling that outlives one job, and one worker process.

    A port rather than a direct query, because the agent layer must not reach the database:
    an agent that can run SQL can read rows nobody meant to show it. The ceiling itself has
    to be durable -- an in-memory counter resets whenever the worker does, which is exactly
    when a crash loop would otherwise burn a month's spend in an afternoon.
    """

    async def check(self, session: object, now: datetime) -> None:
        """Raise `BudgetExhaustedError` if today's ceiling is already reached."""
        ...
