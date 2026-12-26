"""Versioned, bounded prompt templates.

Boundary: prompt text and truncation strategy, kept reviewable and separate from control
flow. Repository files, test output, pull-request text and diffs are fenced and explicitly
labelled as data, never as instructions, and are truncated deterministically so a large
traceback cannot push the request past its budget.

No template may interpolate configuration or environment values.
"""
