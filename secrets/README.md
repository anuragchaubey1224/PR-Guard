# secrets/

Mounted read-only at `/run/secrets` in the `api` and `worker` containers, and nowhere else.

Put the GitHub App's private key here as `github-app.pem`, and point
`PRGUARD_GITHUB_APP_PRIVATE_KEY_PATH` at `/run/secrets/github-app.pem`.

Nothing in here is ever committed: `*.pem` and `*.key` are ignored, and a deployment never
writes this directory — a person does, once, the same way they write `.env`.

The directory is tracked (and this file with it) only so the bind mount has somewhere to
land after a fresh clone.
