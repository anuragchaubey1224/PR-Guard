#!/usr/bin/env bash
# Prove a deployment works, from outside it.
#
# The Phase 11 gate: a signed delivery arrives at the edge, comes back 202, and becomes a job
# row that reaches a terminal state. Run on the host after a deploy, or against a local
# `docker compose up -d`.
#
# It asserts what an operator would check by hand and would get wrong at three in the morning:
# that the 202 is a 202 and not a 200 from a redirect, that the row exists, and that the job
# finished rather than merely being accepted. The last one is the only question that matters
# and the one a `curl` alone cannot answer.
#
# Nothing here writes to the application. The delivery it sends names a repository that does
# not exist, so the worker will refuse it -- which is itself a terminal state, and is the
# point: the path is what is being tested, not GitHub.

set -euo pipefail

COMPOSE_DIR=${COMPOSE_DIR:-/opt/prguard}
ENDPOINT=${ENDPOINT:-http://127.0.0.1/webhooks/github}
TIMEOUT_SECONDS=${TIMEOUT_SECONDS:-120}

cd "${COMPOSE_DIR}"

compose() {
  local files=(--env-file .env)
  [[ -f .env.images ]] && files+=(--env-file .env.images)
  docker compose "${files[@]}" "$@"
}

fail() { printf '✗ %s\n' "$*" >&2; exit 1; }
pass() { printf '✓ %s\n' "$*"; }

# ------------------------------------------------------------------ the edge ---

readiness() {
  local body
  body=$(curl --fail --silent --max-time 10 "${ENDPOINT%/webhooks/github}/health/ready") \
    || fail "the API is not ready"
  pass "ready: ${body}"
}

# ------------------------------------------------------------- the delivery ---

send_a_delivery() {
  local secret delivery payload signature status
  # Read from the host's own `.env`, never passed in: a secret on a command line is in the
  # process table and in the shell's history.
  secret=$(grep -E '^PRGUARD_GITHUB_WEBHOOK_SECRET=' .env | cut -d= -f2-) \
    || fail "no webhook secret is configured"
  [[ -n ${secret} ]] || fail "the webhook secret is empty"

  delivery="smoke-$(date -u +%Y%m%dT%H%M%SZ)-$$"
  # A repository that does not exist, so no real pull request is ever touched. The head SHA
  # is this run's marker: it is what the job row is found by.
  payload=$(cat <<JSON
{"action":"opened",
 "repository":{"id":1,"full_name":"prguard-smoke/does-not-exist"},
 "pull_request":{"number":1,"draft":false,
   "head":{"sha":"$(printf '%040d' 0 | tr '0' 'f')","repo":{"id":1}},
   "base":{"sha":"$(printf '%040d' 0)"},
   "user":{"login":"smoke","type":"User"}}}
JSON
)
  # Over the raw bytes, which is what the application verifies. Signing a re-serialized copy
  # is the classic way to make a signature check pass locally and fail in production.
  signature="sha256=$(printf '%s' "${payload}" | openssl dgst -sha256 -hmac "${secret}" -r | cut -d' ' -f1)"

  status=$(curl --silent --output /dev/null --write-out '%{http_code}' --max-time 15 \
    --request POST "${ENDPOINT}" \
    --header "Content-Type: application/json" \
    --header "X-GitHub-Event: pull_request" \
    --header "X-GitHub-Delivery: ${delivery}" \
    --header "X-Hub-Signature-256: ${signature}" \
    --data-binary "${payload}")

  # Exactly 202. A 200 would mean a redirect answered instead of the endpoint, and a 2xx
  # range check would accept it.
  [[ ${status} == "202" ]] || fail "the edge answered ${status}, not 202"
  pass "accepted: ${delivery}"
  printf '%s' "${delivery}"
}

# ------------------------------------------------------------------- the job ---

query() {
  compose exec -T postgres psql --quiet --no-align --tuples-only \
    --username "${POSTGRES_USER:-prguard}" --dbname "${POSTGRES_DB:-prguard}" \
    --command "$1"
}

wait_for_a_terminal_state() {
  local delivery=$1 waited=0 state
  while (( waited < TIMEOUT_SECONDS )); do
    state=$(query "SELECT state FROM pr_jobs WHERE delivery_id = '${delivery}';" | tr -d ' ')
    case ${state} in
      "")
        fail "no job row was created for ${delivery}"
        ;;
      succeeded|failed_tests|failed_unverified|failed_infra|skipped_fork|skipped_policy|superseded|deadline_exceeded|dead_letter)
        pass "terminal after ${waited}s: ${state}"
        return
        ;;
    esac
    sleep 3
    waited=$(( waited + 3 ))
  done
  fail "the job was still ${state} after ${TIMEOUT_SECONDS}s"
}

# -------------------------------------------------------------- the host ---

assert_nothing_was_left_behind() {
  local containers
  containers=$(docker ps --quiet --filter "label=prguard.owner=prguard" | wc -l | tr -d ' ')
  [[ ${containers} == "0" ]] || fail "${containers} sandbox container(s) are still running"
  pass "no sandbox containers remain"

  printf '    memory: '
  free -m | awk '/^Mem:/ {printf "%s MB used of %s MB\n", $3, $2}'
}

main() {
  readiness
  local delivery
  delivery=$(send_a_delivery | tail -1)
  wait_for_a_terminal_state "${delivery}"
  assert_nothing_was_left_behind
  printf '\nthe deployment works\n'
}

main "$@"
