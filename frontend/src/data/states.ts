/** The job states, exactly as `app/core/enums.py` declares them. */
export const JOB_STATES = [
  "accepted",
  "queued",
  "running",
  "reviewing",
  "repairing",
  "publishing",
  "succeeded",
  "failed_tests",
  "failed_unverified",
  "failed_infra",
  "skipped_fork",
  "skipped_policy",
  "superseded",
  "deadline_exceeded",
  "dead_letter",
] as const;

export type JobState = (typeof JOB_STATES)[number];

/**
 * How each state reads.
 *
 * `tone` picks the colour, and every place a tone is rendered also renders the
 * glyph and the state's own name -- the status palette is not distinguishable by
 * hue alone (good against critical measures a CVD separation of 4.0), so colour
 * is never the only channel.
 */
export const STATE_TONE: Record<JobState, "progress" | "good" | "warning" | "critical" | "neutral"> =
  {
    accepted: "progress",
    queued: "progress",
    running: "progress",
    reviewing: "progress",
    repairing: "progress",
    publishing: "progress",
    succeeded: "good",
    failed_tests: "warning",
    failed_unverified: "warning",
    failed_infra: "critical",
    skipped_fork: "neutral",
    skipped_policy: "neutral",
    superseded: "neutral",
    deadline_exceeded: "critical",
    dead_letter: "critical",
  };

export const TONE_GLYPH: Record<"progress" | "good" | "warning" | "critical" | "neutral", string> = {
  progress: "◐",
  good: "✓",
  warning: "!",
  critical: "×",
  neutral: "–",
};

/**
 * The transition table, transcribed from `_FORWARD_TRANSITIONS` and
 * `_ESCAPE_TRANSITIONS` in `app/core/enums.py`.
 *
 * The escapes are listed once rather than repeated on every row, which is how
 * the source does it and for the same reason: a newer revision can arrive, the
 * deadline can elapse and infrastructure can fail at any point, and writing
 * that out fifteen times is how a table acquires a hole.
 */
export const FORWARD: Partial<Record<JobState, JobState[]>> = {
  accepted: ["queued", "skipped_fork", "skipped_policy"],
  queued: ["running"],
  running: ["reviewing", "repairing", "publishing", "skipped_policy"],
  reviewing: ["repairing", "publishing"],
  repairing: ["reviewing", "publishing"],
  publishing: ["succeeded", "failed_tests", "failed_unverified"],
};

export const ESCAPES: JobState[] = [
  "superseded",
  "deadline_exceeded",
  "failed_infra",
  "dead_letter",
];

export const TERMINAL: JobState[] = [
  "succeeded",
  "failed_tests",
  "failed_unverified",
  "failed_infra",
  "skipped_fork",
  "skipped_policy",
  "superseded",
  "deadline_exceeded",
  "dead_letter",
];

/** Why each state exists, in one line. The point of the section is that the
 *  taxonomy is honest: three different "it did not work" states, because they
 *  mean three different things to whoever reads the comment. */
export const STATE_MEANING: Record<JobState, string> = {
  accepted: "The delivery was signed and written down. Nothing has run.",
  queued: "Handed to the queue by the dispatcher, not by the request.",
  running: "One worker owns it. The conditional update is the lock.",
  reviewing: "The suite has run and a model is being asked about it.",
  repairing: "A patch has been proposed and is being validated or verified.",
  publishing: "The report is stored. The comment has not landed yet.",
  succeeded: "The suite passed — as submitted, or after a patch that was verified.",
  failed_tests: "The suite failed and no repair was attempted.",
  failed_unverified: "A patch was proposed and did not make the suite pass. Said plainly.",
  failed_infra: "Docker or a service failed. This says nothing about the code.",
  skipped_fork: "From a fork. Never run — that is the whole attack.",
  skipped_policy: "A draft, a bot author, or outside the allowlist.",
  superseded: "A newer commit arrived. Reviewing the old one would waste a container.",
  deadline_exceeded: "The job ran out of time. What was learned is still published.",
  dead_letter: "The delivery failed its attempt budget and will not be retried on its own.",
};
