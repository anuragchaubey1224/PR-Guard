"""Report rendering and outbound sanitization.

Boundary: presentation, kept out of the graph and the worker. Produces bounded Markdown
that always states whether a patch was verified, and always states that the patch was not
pushed.

Model output is untrusted on the way out as well: `@mentions` and `#issue` references are
escaped so a generated comment cannot notify people or cross-link issues, raw HTML is
stripped, and a PRGuard marker emitted by the model is never accepted.
"""
