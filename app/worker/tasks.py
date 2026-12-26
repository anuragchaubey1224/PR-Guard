"""ARQ job entry points and run orchestration.

Boundary: queue adapter to business flow. Loads the persisted job, refuses to re-run
terminal or superseded work, and drives checkout, dependency materialization, the initial
test run, the agent graph, report formatting and publication, recording each transition.

Every job carries a global wall-clock deadline: on breach it publishes an honest partial
report instead of being killed mid-run and retried. Blocking Docker and git work never runs
on the event loop.
"""
