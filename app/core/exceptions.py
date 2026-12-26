"""The PRGuard error taxonomy.

Boundary: distinguishes the four failure classes that drive every retry decision --
a deterministic test failure, an infrastructure failure, a policy rejection and a fatal
error -- and carries the `retryable` and `consumes_attempt` flags with the error itself.

Only a deterministic pytest failure may consume one of the three patch attempts;
infrastructure failures use a separate bounded counter and are never shown to the agents
as a code failure.
"""
