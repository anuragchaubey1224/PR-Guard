/**
 * The three comments PRGuard can post, in the words it actually uses.
 *
 * The headlines and the explanations are copied from `VERDICT_BANNERS` in
 * `app/services/report_formatter.py`; the section headings, the footer fields
 * and the ordering come from the same module's `render`. The repository and the
 * patch are invented. The point of showing three rather than one is the middle
 * column: a system that only ever shows its successes is not telling you what
 * it does when it fails.
 */

export type Verdict = {
  id: string;
  /** The `ReportVerdict` member this renders. */
  verdict: string;
  tab: string;
  headline: string;
  explanation: string;
  tone: "good" | "warning" | "critical";
  findings: { severity: string; title: string; detail: string }[];
  patch?: { lines: string[] };
  noPatch?: string;
  summary: string[];
  footer: { label: string; value: string }[];
};

export const VERDICTS: Verdict[] = [
  {
    id: "verified",
    verdict: "repaired_and_verified",
    tab: "A verified fix",
    headline: "Suggested fix, verified",
    explanation: "The suite failed, and the patch below made it pass in a sandbox.",
    tone: "good",
    findings: [
      {
        severity: "high",
        title: "Off-by-one in `sum_line_items`",
        detail: "The subtraction drops the last line item from every invoice total.",
      },
    ],
    patch: {
      lines: [
        "--- a/billing/totals.py",
        "+++ b/billing/totals.py",
        "@@ -12,7 +12,7 @@ def sum_line_items(values: list[int]) -> int:",
        '     """Total of every line item on the invoice."""',
        "     if not values:",
        "         return 0",
        "-    return sum(values) - 1",
        "+    return sum(values)",
      ],
    },
    summary: [
      "On arrival, the suite failed.",
      "After the last attempted patch, the suite passed.",
      "Patches attempted: 1 (each one run against the full suite in a fresh sandbox).",
    ],
    footer: [
      { label: "Commit reviewed", value: "9f3c1ab" },
      { label: "Verdict", value: "repaired_and_verified (verified)" },
      { label: "Patch attempts", value: "1" },
      { label: "Infrastructure retries", value: "0" },
      { label: "Model tokens", value: "25,420 in, 480 out" },
    ],
  },
  {
    id: "unverified",
    verdict: "unverified_after_attempts",
    tab: "No fix that worked",
    headline: "Not fixed",
    explanation: "The suite failed and no attempted patch made it pass.",
    tone: "warning",
    findings: [
      {
        severity: "high",
        title: "`test_concurrent_writes` fails intermittently",
        detail: "Two workers write the same row; the failure depends on which commits first.",
      },
      {
        severity: "medium",
        title: "No lock around the read-modify-write",
        detail: "A patch that adds one changes behaviour the tests do not cover.",
      },
    ],
    summary: [
      "On arrival, the suite failed.",
      "After the last attempted patch, the suite failed.",
      "Patches attempted: 3 (each one run against the full suite in a fresh sandbox).",
    ],
    footer: [
      { label: "Commit reviewed", value: "c71e40d" },
      { label: "Verdict", value: "unverified_after_attempts (not verified)" },
      { label: "Patch attempts", value: "3" },
      { label: "Infrastructure retries", value: "0" },
      { label: "Model tokens", value: "61,204 in, 1,902 out" },
    ],
  },
  {
    id: "infra",
    verdict: "infra_degraded",
    tab: "It could not finish",
    headline: "Could not finish",
    explanation: "The sandbox or a service kept failing, so this says nothing about your code.",
    tone: "critical",
    findings: [],
    noPatch:
      "The sandbox was killed by the kernel's out-of-memory handler on each of two attempts. That is a limit on this host, not a fact about this pull request.",
    summary: [
      "On arrival, the suite did not run to completion.",
      "Patches attempted: 0.",
    ],
    footer: [
      { label: "Commit reviewed", value: "2b8d5f1" },
      { label: "Verdict", value: "infra_degraded (not verified)" },
      { label: "Patch attempts", value: "0" },
      { label: "Infrastructure retries", value: "2" },
      { label: "Model tokens", value: "0 in, 0 out" },
    ],
  },
];
