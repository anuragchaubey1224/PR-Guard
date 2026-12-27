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
