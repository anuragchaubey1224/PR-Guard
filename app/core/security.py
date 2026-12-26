"""Webhook authentication.

Boundary: signature verification only, kept out of route logic. Computes HMAC-SHA256 over
the exact raw request body, accepts only the `sha256=<hex>` form, and compares in constant
time. Missing, malformed and mismatched signatures are all rejected without logging the
body.
"""
