# The host checklist

What this system guards against is in the code and in the tests: the webhook signature, the
sandbox flags, the patch validator, the redaction, the outbound sanitization. Each has tests
that fail if it is removed.

What it cannot guard against is the host it runs on. This file is the part a person has to do,
and the part nobody remembers to do twice.

## Before the first deploy

- [ ] **SSH is keys only.** `PasswordAuthentication no`, `PermitRootLogin no`,
      `KbdInteractiveAuthentication no` in `/etc/ssh/sshd_config`, then `sshd -t` and reload.
      The deploy key is its own key, with no passphrase (CI cannot type one) and no access to
      anything but this host.
- [ ] **Only 22, 80 and 443 are reachable.** Everything else is closed at the provider's
      firewall, not only at the host's: the compose file publishes nothing else, but a
      misconfiguration should not be the only thing standing between PostgreSQL and the
      internet.
- [ ] **Unattended upgrades are on** for security updates, and the host reboots itself for a
      kernel update in a window you choose. An unpatched kernel on a box that runs untrusted
      code is the one risk this project's own isolation does not reduce.
- [ ] **`/opt/prguard/.env` is `0600` and owned by root.** It holds every credential. Check it
      after every manual edit, because an editor that writes a new file gives it the umask's
      permissions rather than the old file's.
- [ ] **A certificate exists and renews.** certbot's timer, and a renewal hook that reloads
      nginx. A certificate that expires takes the webhook down, and GitHub's delivery retries
      will have given up by the time anybody notices.
- [ ] **The GitHub App's permissions are the minimum.** Pull requests: read and write, for the
      one comment. Contents: read. Checks: read. Nothing else, and in particular not
      `contents: write` -- this system never pushes, and an App that cannot push cannot be
      made to by any bug in it.
- [ ] **A spend limit exists at the model provider**, set below what a month of expected
      traffic costs. PRGuard has its own per-job and per-day budgets, but those are enforced
      by the code being correct; this one is enforced by somebody else.

## Every month

- [ ] **Rotate the webhook secret and the App's private key.** Both are a `.env` edit and a
      `docker compose up -d`; the App's key rotates in GitHub's settings first. A key that has
      never been rotated is a key whose rotation has never been tested.
- [ ] **Read the audit table.** `SELECT event_type, count(*) FROM audit_events WHERE created_at
      > now() - interval '30 days' GROUP BY 1;` -- a refusal that is suddenly common is either
      an attack or a bug, and both are worth knowing about.
- [ ] **Check the disk.** `df -h` and `docker system df`. The retention pass and the prune cron
      should hold it flat; if they are not, the cron is failing silently.
- [ ] **Check that the free tier has not expired.** Whatever this host is running on, the
      twelve-month clock is the single most likely cause of an outage that looks like a bug.

## After any incident involving the sandbox

- [ ] **Assume the sandbox's contents are known to whoever opened the pull request.** It holds
      the repository's own source and nothing else -- no credentials, no network, no socket --
      which is what makes this list short. Verify that is still true:
      `uv run pytest -m docker tests/docker/test_sandbox_isolation.py`.
- [ ] **Check for containers the janitor did not remove.**
      `docker ps -a --filter label=prguard.owner=prguard`. The expected answer is none.

## What is deliberately not here

**Intrusion detection, a WAF, fail2ban.** The attack surface is one POST endpoint that
verifies an HMAC over its raw body before it does anything else, and two health endpoints
behind a rate limit. Adding more to inspect that traffic would spend memory from a 1 GB
budget to watch a door that is already locked.

**Secrets management.** A single host with a single `.env` is the right size for this. A vault
would add a dependency whose outage takes the system down, to protect credentials that are
already readable only by root on a box where root is the trust boundary anyway.
