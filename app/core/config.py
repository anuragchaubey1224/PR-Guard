"""Typed, environment-backed settings.

Boundary: the only place the process environment is read. Every limit, timeout and
credential is declared here with validation, so no module invents a magic number.
The names and safe defaults are mirrored in .env.example.
"""
