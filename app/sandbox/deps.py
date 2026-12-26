"""Two-stage offline dependency materialization.

Boundary: turns a pull request's declared dependencies into a read-only `/deps` directory
without ever executing untrusted code with network access.

Stage A runs `pip download --only-binary=:all:` with network from a trusted, secret-free
container. Because only wheels are accepted, no package code is executed: this stage
handles untrusted *data* with a trusted tool. Stage B installs those wheels offline with
`--no-index --find-links` into `/deps`. The untrusted test container then mounts `/deps`
read-only with PYTHONPATH and never runs a package manager.

Requirements naming VCS, URL, local-path or editable sources, and packages published
without a wheel, are rejected as policy failures and reported by name. Both stages use the
same image digest as the sandbox so the resulting binaries match its ABI.
"""
