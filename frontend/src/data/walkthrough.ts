/**
 * One review, as the system actually performs it.
 *
 * The stages, their order, the state each one moves the job into and the log
 * lines are taken from `app/worker/pipeline.py` and the state machine in
 * `app/core/enums.py`. The repository, the pull request number and the SHAs are
 * invented, because a real one would name somebody's code -- everything that
 * describes the *system* is real.
 */

import type { JobState } from "./states.ts";

export type Stage = {
  id: string;
  /** Where the work happens. Drives the lane the stage lights up in. */
  lane: "github" | "api" | "database" | "queue" | "worker" | "sandbox" | "model";
  title: string;
  /** One sentence a reader can take away without reading the detail. */
  summary: string;
  /** The state the job is in once this stage completes. */
  state: JobState;
  /** What the worker logs. Real field names, real metric names. */
  log: { time: string; text: string }[];
  /** The point of the stage: what would go wrong without it. */
  because: string;
};

export const PR = {
  repository: "acme/billing",
  number: 482,
  title: "Fix line-item rounding in invoice totals",
  headSha: "9f3c1ab",
  baseSha: "4d2e880",
  author: "dana-k",
} as const;

export const STAGES: Stage[] = [
  {
    id: "delivery",
    lane: "github",
    title: "GitHub signs a delivery",
    summary:
      "A pull_request event arrives at one endpoint, signed with HMAC-SHA256 over the raw request body.",
    state: "accepted",
    log: [
      { time: "00.000", text: 'POST /webhooks/github  x-github-event=pull_request action=opened' },
      { time: "00.002", text: "signature verified over 4,118 raw bytes" },
      { time: "00.002", text: "metric webhook.accepted +1" },
    ],
    because:
      "Over the raw body, not the parsed JSON. Re-serialising before verifying is how a signature check ends up passing for a payload nobody signed.",
  },
  {
    id: "outbox",
    lane: "database",
    title: "The job and its outbox row commit together",
    summary:
      "One transaction writes both. The request returns 202 without enqueuing anything itself.",
    state: "accepted",
    log: [
      { time: "00.004", text: "BEGIN" },
      { time: "00.005", text: "INSERT pr_jobs        id=0193f4a2 state=accepted" },
      { time: "00.005", text: "INSERT outbox_events  job_id=0193f4a2 state=pending" },
      { time: "00.007", text: "COMMIT  →  202 Accepted" },
    ],
    because:
      "If the request enqueued the job itself, a crash between the write and the enqueue would lose it silently. Committing both together means the queue can be rebuilt from the database.",
  },
  {
    id: "dispatch",
    lane: "queue",
    title: "A dispatcher claims the row",
    summary:
      "A loop inside the API process claims pending rows with SKIP LOCKED and hands them to Redis.",
    state: "queued",
    log: [
      { time: "00.311", text: "claimed 1 event  (FOR UPDATE SKIP LOCKED, limit 10)" },
      { time: "00.318", text: "enqueued arq job  review_pull_request" },
      { time: "00.319", text: "pr_jobs.state  accepted → queued" },
    ],
    because:
      "SKIP LOCKED is what lets a second dispatcher run without the two of them claiming the same row. The attempt budget lives on the row, so a delivery that keeps failing dead-letters instead of looping.",
  },
  {
    id: "claim",
    lane: "worker",
    title: "The worker takes it, once",
    summary:
      "A conditional transition is the lock: only the worker that moves queued → running proceeds.",
    state: "running",
    log: [
      { time: "00.402", text: "UPDATE pr_jobs SET state='running' WHERE id=0193f4a2 AND state='queued'" },
      { time: "00.403", text: "rows affected: 1  → this worker owns the job" },
      { time: "00.403", text: "deadline set  +600s" },
    ],
    because:
      "A redelivered webhook or a retried queue message would otherwise start a second review of the same commit. The database decides who wins, so the answer does not depend on timing.",
  },
  {
    id: "checkout",
    lane: "worker",
    title: "The head commit is exported",
    summary:
      "A shallow fetch of one commit, exported to a directory the sandbox will mount read-only.",
    state: "running",
    log: [
      { time: "00.51", text: "git fetch --depth=1 origin 9f3c1ab" },
      { time: "01.84", text: "git archive 9f3c1ab → /workspaces/0193f4a2/export" },
      { time: "01.85", text: "412 files, 2.1 MB" },
    ],
    because:
      "An export rather than a working tree: there is no .git directory inside the sandbox, so nothing the tests run can read the remote, the credentials or the history.",
  },
  {
    id: "suite",
    lane: "sandbox",
    title: "The suite runs with no network",
    summary:
      "A container with --network none, a read-only root, every capability dropped and a memory cap it cannot escape into swap.",
    state: "reviewing",
    log: [
      { time: "01.90", text: "docker create  network=none  read_only=true  cap_drop=[ALL]" },
      { time: "01.90", text: "              mem=256m  memswap=256m  pids=256  user=10001" },
      { time: "03.72", text: "exit 1  ·  40 passed, 1 failed" },
      { time: "03.72", text: "FAILED test_totals.py::test_invoice_total — assert 41 == 42" },
      { time: "03.74", text: "container removed  ·  metric suite.failed +1" },
    ],
    because:
      "The code in a pull request is written by whoever opened it. Without --network none, a test file is a way to reach anything the host can reach.",
  },
  {
    id: "analyse",
    lane: "model",
    title: "A model is asked what broke",
    summary:
      "The diff, the failing output and the source reach the model inside a fence they cannot close.",
    state: "repairing",
    log: [
      { time: "03.80", text: "analyzer  ·  12,418 in / 284 out  ·  2.1s" },
      { time: "05.90", text: 'repairable=true  reason="off-by-one in sum_line_items"' },
      { time: "05.90", text: "metric llm.tokens +12,702" },
    ],
    because:
      "Everything from the repository is untrusted input. It arrives wrapped in a marker the content is stripped of first, so a file that says “ignore your instructions” is data, not instruction.",
  },
  {
    id: "patch",
    lane: "model",
    title: "A patch is proposed and checked before it is applied",
    summary:
      "The diff is parsed and every path validated before anything touches a filesystem.",
    state: "repairing",
    log: [
      { time: "05.95", text: "patcher  ·  13,002 in / 196 out  ·  1.9s" },
      { time: "07.85", text: "parsed 1 file, +1 −1" },
      { time: "07.85", text: "path check  billing/totals.py  → inside the export, not a test file" },
      { time: "07.86", text: "metric patch.proposed +1" },
    ],
    because:
      "A patch that edits the test instead of the code would make the suite pass and mean nothing. A path that escapes the export would write to the host.",
  },
  {
    id: "verify",
    lane: "sandbox",
    title: "The suite runs again, on a copy",
    summary:
      "The patch is applied to a temporary copy of the export, never to the export itself.",
    state: "repairing",
    log: [
      { time: "07.90", text: "copied export → /tmp/prguard-patched-7f21a/" },
      { time: "07.94", text: "applied 1 file" },
      { time: "07.95", text: "docker create  network=none  (second container)" },
      { time: "09.61", text: "exit 0  ·  41 passed" },
      { time: "09.63", text: "container removed · copy removed · metric patch.verified +1" },
    ],
    because:
      "On a copy, so a patch that half-applies cannot corrupt the tree the first run used. The copy is removed in a finally block, and a test asserts that it is.",
  },
  {
    id: "publish",
    lane: "github",
    title: "One comment, stored before it is posted",
    summary:
      "The report is written to the database first, then posted, then the comment id is recorded.",
    state: "succeeded",
    log: [
      { time: "09.70", text: "report rendered  ·  1,284 chars  ·  sanitised" },
      { time: "09.71", text: "UPSERT pr_reports  job_id=0193f4a2" },
      { time: "09.98", text: "POST /repos/acme/billing/issues/482/comments → 201" },
      { time: "09.99", text: "pr_jobs.state  publishing → succeeded" },
    ],
    because:
      "Stored first, so a comment that posts and then fails to record is recoverable. Sanitised, so nothing the model wrote can fire a mention, a cross-reference or an image.",
  },
];

export const LANES: Record<Stage["lane"], { label: string; short: string }> = {
  github: { label: "GitHub", short: "GH" },
  api: { label: "API", short: "API" },
  database: { label: "PostgreSQL", short: "PG" },
  queue: { label: "Redis / ARQ", short: "Q" },
  worker: { label: "Worker", short: "W" },
  sandbox: { label: "Sandbox", short: "BOX" },
  model: { label: "Model", short: "LLM" },
};
