#!/usr/bin/env bash
# Prepare a fresh host to run PRGuard.
#
# Idempotent: every step checks before it acts, so this can be re-run after a kernel upgrade
# or a rebuild without producing a second swapfile or a duplicate cron entry.
#
# What it does and why, in the order it matters:
#
#   1. A 2 GB swapfile with `vm.swappiness=10`. Not to run in swap -- §4's budget fits in
#      memory -- but to absorb a control-plane spike instead of having the kernel kill
#      PostgreSQL. The sandbox is explicitly denied swap by the runner (`--memory-swap`
#      equal to `--memory`), so this cannot be used to work around a sandbox OOM.
#   2. Docker's own log and image growth, capped. On a small host, an unbounded log and an
#      accumulating image cache are the two things that fill the disk first, and a full disk
#      fails every service at once.
#   3. A prune and a retention pass on a schedule, because both of those are maintenance that
#      nobody performs by hand twice.
#
# Run as root on the deployment host. It touches nothing inside the application.

set -euo pipefail

SWAPFILE=/swapfile
SWAP_SIZE_MB=2048
COMPOSE_DIR=${COMPOSE_DIR:-/opt/prguard}

log() { printf '==> %s\n' "$*"; }

require_root() {
  if [[ ${EUID} -ne 0 ]]; then
    echo "this script configures the host and must run as root" >&2
    exit 1
  fi
}

ensure_swap() {
  if swapon --show=NAME --noheadings | grep -qx "${SWAPFILE}"; then
    log "swap is already active"
    return
  fi
  if [[ ! -f ${SWAPFILE} ]]; then
    log "creating a ${SWAP_SIZE_MB} MB swapfile"
    # `fallocate` is instant but leaves a sparse file on some filesystems, which swap refuses.
    # `dd` is slower and always produces what swap needs.
    dd if=/dev/zero of="${SWAPFILE}" bs=1M count="${SWAP_SIZE_MB}" status=none
    chmod 600 "${SWAPFILE}"
    mkswap "${SWAPFILE}" >/dev/null
  fi
  swapon "${SWAPFILE}"
  if ! grep -q "^${SWAPFILE}" /etc/fstab; then
    printf '%s none swap sw 0 0\n' "${SWAPFILE}" >> /etc/fstab
  fi
}

ensure_swappiness() {
  # 10, not 60. The default would page out a process that is merely idle, and the first thing
  # to go idle here is the worker between jobs -- which then takes a second to respond to the
  # next one for no reason. Low enough to keep the working set resident, above zero so the
  # swapfile is actually available when the alternative is the OOM killer.
  local conf=/etc/sysctl.d/60-prguard.conf
  if [[ ! -f ${conf} ]]; then
    log "setting vm.swappiness and vm.overcommit_memory"
    cat > "${conf}" <<'SYSCTL'
vm.swappiness = 10
# Heuristic overcommit. PostgreSQL asks for more than it uses and a strict policy refuses
# allocations it would never have made.
vm.overcommit_memory = 0
SYSCTL
  fi
  sysctl --quiet --load="${conf}"
}

ensure_docker_limits() {
  local conf=/etc/docker/daemon.json
  if [[ -f ${conf} ]] && grep -q 'max-size' "${conf}"; then
    log "docker logging is already capped"
    return
  fi
  log "capping docker's default log size"
  mkdir -p /etc/docker
  cat > "${conf}" <<'DAEMON'
{
  "log-driver": "json-file",
  "log-opts": { "max-size": "10m", "max-file": "3" },
  "live-restore": true
}
DAEMON
  systemctl reload docker 2>/dev/null || systemctl restart docker
}

ensure_maintenance_cron() {
  local cron=/etc/cron.d/prguard
  if [[ -f ${cron} ]]; then
    log "maintenance schedule is already installed"
    return
  fi
  log "installing the prune and retention schedule"
  cat > "${cron}" <<CRON
# PRGuard host maintenance. Times are UTC and deliberately off the hour: a prune that starts
# exactly at 03:00 competes with every other cron job on every other host in the region.
SHELL=/bin/bash
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

# Images and build cache, daily. Volumes are never pruned: the named volumes in this
# deployment hold the database.
17 3 * * * root docker image prune --all --force --filter until=168h >/dev/null 2>&1
23 3 * * * root docker builder prune --all --force >/dev/null 2>&1

# The application's own retention pass: audit and sandbox output rows older than 30 days,
# reports older than 180. Run through the API image so it uses the same settings and the same
# migrations as everything else.
41 3 * * * root cd ${COMPOSE_DIR} && docker compose run --rm --no-deps api python -m app.db.retention >/dev/null 2>&1
CRON
  chmod 644 "${cron}"
}

main() {
  require_root
  ensure_swap
  ensure_swappiness
  ensure_docker_limits
  ensure_maintenance_cron
  log "host prepared"
  free -m | sed -n '1,3p'
}

main "$@"
