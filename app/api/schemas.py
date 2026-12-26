"""The subset of a GitHub webhook payload that PRGuard reads.

Boundary: parsing and validating untrusted request bodies into facts the rest of the system
can rely on. Every field modelled here is one the system acts on; the delivery carries
hundreds more, and each one modelled would be more surface to validate and more to go wrong.

Unknown fields are ignored, not rejected. This is the opposite of the rule for settings,
where an unrecognised `PRGUARD_*` variable is a typo worth failing over. Here an
unrecognised field is GitHub shipping a feature, and rejecting it would turn their release
into our outage.

The strings that reach the filesystem and the database are constrained at this edge, so a
malformed delivery is a 400 rather than a constraint violation several layers down.
"""

from typing import Annotated, Final, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.db.repositories import NewJob

BOT_AUTHOR_TYPE: Final = "Bot"
"""The value GitHub uses in `user.type` for an app or bot account."""

Sha = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{40}$")]
"""A full git object id, lowercase.

Anchored at both ends. Pydantic compiles these with Rust's regex engine, where `$` means the
end of the text -- not Python's `$`, which also matches before a trailing newline -- so a
SHA with whitespace around it is refused. `\\A` and `\\Z` are not available there at all:
the engine rejects them when the model is built.

Lowercase because the database stores what arrives and the supersede lookup compares SHAs as
text, so one uppercase delivery would stop matching its siblings.
"""

RepositoryName = Annotated[
    str,
    StringConstraints(pattern=r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$", max_length=255),
]
"""`owner/repo`, in the character set GitHub actually permits.

Constrained because this value becomes part of a workspace path during checkout. Anything
with a slash of its own, a `..` segment or a null byte never reaches that code.
"""


class _Payload(BaseModel):
    """Shared configuration for every model parsed from a delivery."""

    model_config = ConfigDict(frozen=True, extra="ignore")


class Repository(_Payload):
    """The repository the event is about."""

    id: int = Field(ge=1)
    full_name: RepositoryName


class HeadRepository(_Payload):
    """The repository a branch lives in. Only its identity is needed."""

    id: int = Field(ge=1)


class GitRef(_Payload):
    """One side of the comparison: a commit, and the repository it came from."""

    sha: Sha
    # Null when the source repository has been deleted, which GitHub does send.
    repo: HeadRepository | None = None


class Author(_Payload):
    """Who opened the pull request."""

    login: Annotated[str, StringConstraints(max_length=255)]
    type: Annotated[str, StringConstraints(max_length=32)] = "User"


class PullRequest(_Payload):
    """The pull request itself, reduced to what the skip policy and the run need."""

    number: int = Field(ge=1)
    draft: bool = False
    head: GitRef
    base: GitRef
    # Null for a pull request opened by an account that no longer exists.
    user: Author | None = None


class PullRequestEvent(_Payload):
    """A `pull_request` delivery, validated.

    Carries the two derived facts that need both halves of the payload to establish, so no
    caller has to rediscover how to compute them.
    """

    action: Annotated[str, StringConstraints(max_length=32)]
    repository: Repository
    pull_request: PullRequest

    @model_validator(mode="after")
    def _head_and_base_are_distinct_commits(self) -> Self:
        # Equal SHAs would mean there is nothing to review, and the pair is used to compute
        # the diff, so an empty range is better refused at the edge than reasoned about in
        # the graph.
        if self.pull_request.head.sha == self.pull_request.base.sha:
            raise ValueError("head and base point at the same commit")
        return self

    @property
    def is_fork(self) -> bool:
        """Whether the head branch lives in a different repository.

        A missing head repository counts as a fork. The guarantee needed is "this code is
        from the repository that installed us", and an absent id cannot establish it -- so
        the unverifiable case is refused rather than assumed safe. Forks are where untrusted
        code and uncapped spend would enter, which makes this the expensive thing to get
        backwards.
        """
        head_repository = self.pull_request.head.repo
        if head_repository is None:
            return True
        return head_repository.id != self.repository.id

    @property
    def author_login(self) -> str | None:
        return self.pull_request.user.login if self.pull_request.user else None

    @property
    def is_bot_author(self) -> bool:
        """Whether GitHub says an app or bot opened this.

        Only what the payload states. Whether a given human-typed login is really automation
        is the configured allowlist's business, not this model's.
        """
        return self.pull_request.user is not None and self.pull_request.user.type == BOT_AUTHOR_TYPE

    def as_new_job(self, *, delivery_id: str, event: Literal["pull_request"]) -> NewJob:
        """Describe this delivery as the row that would record it.

        Here rather than in the route, so the mapping from payload to stored job is one
        tested thing instead of a sequence of field assignments inside a request handler.
        """
        head_repository = self.pull_request.head.repo
        return NewJob(
            delivery_id=delivery_id,
            event=event,
            action=self.action,
            repository_full_name=self.repository.full_name,
            repository_id=self.repository.id,
            pr_number=self.pull_request.number,
            head_sha=self.pull_request.head.sha,
            base_sha=self.pull_request.base.sha,
            head_repository_id=head_repository.id if head_repository else None,
            is_fork=self.is_fork,
            is_draft=self.pull_request.draft,
            author_login=self.author_login,
        )
