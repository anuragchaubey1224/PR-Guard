"""Analyzer, Patch Generator, Verifier and Code Reviewer node boundaries.

Boundary: one responsibility per node, each receiving only injected ports so nodes stay
independently testable and privilege-free. The verifier is handed a narrowed
verification-only port rather than the sandbox runner itself.
"""
