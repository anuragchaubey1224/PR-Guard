"""Unified-diff validation and application.

Boundary: decides whether a generated diff may be applied at all, and applies it only to a
disposable copy of the exported tree -- never to the trusted export, and never through a
shell `patch` or a `git apply` against trusted files.

Rejects malformed, truncated, oversized and binary diffs, path traversal, absolute paths,
symlinks, mode changes and denylisted paths. Dependency manifests and lockfiles are
refused as well: verification runs against the `/deps` directory built from the original
declaration, so such a patch could not be honestly verified.
"""
