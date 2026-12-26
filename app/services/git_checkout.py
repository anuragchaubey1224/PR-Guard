"""Source acquisition for the exact pull-request head SHA.

Boundary: network-side checkout, which is why it lives on the trusted worker and not in the
sandbox. Fetches into a staging directory that is never mounted, then exports a clean tree
from it -- no `.git`, and therefore no credential, hook, submodule or LFS pointer reaches a
container. Only the export is mounted.

Credentials are passed by environment or credential helper, never in a remote URL or on a
command line. Size and file-count caps apply, and every workspace is removed even when the
fetch fails.
"""
