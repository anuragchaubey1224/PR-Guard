"""The typed LangGraph state.

Boundary: the shape of one job's in-memory execution -- immutable pull-request identity and
head SHA, the test result, the validated patch attempt count, the separate infrastructure
retry count, candidate and verified diffs, findings, token usage and the deadline.

Keeping the two counters distinct is what stops an infrastructure failure from being spent
as a code-fix attempt.
"""
