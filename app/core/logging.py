"""Structured logging with correlation ids and redaction.

Boundary: logging configuration only. Emits JSON records carrying the delivery id and job
id so an asynchronous run can be followed end to end, and filters known secret values out
of every record.

Raw webhook bodies, authentication headers, environment values and full model prompts are
never logged.
"""
