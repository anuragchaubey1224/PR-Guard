/**
 * Every number this site shows, in one place, with its provenance.
 *
 * These are measurements, not illustrations. The durations and the memory
 * figures come from `tests/docker/test_soak.py`, which runs ten reviews in a row
 * against a real PostgreSQL and a real Docker daemon; the test counts come from
 * the three test tiers. Nothing here is rounded in a flattering direction.
 *
 * Two caveats travel with them and are shown on the page rather than buried
 * here: the peak resident figure is a pytest process (which also holds the test
 * harness), not the deployed worker container, and the durations are from an
 * arm64 laptop rather than from the amd64 host this is sized for.
 */

export const SOAK = {
  runs: 10,
  greenMedianSeconds: 2.28,
  repairedMedianSeconds: 4.6,
  slowestSeconds: 5.03,
  peakResidentMib: 177.2,
  residentGrowthMib: 0,
  containersLeft: 0,
  workspacesLeft: 0,
  descriptorsSettled: 104,
} as const;

/** Per-run durations from the soak, alternating the two paths. */
export const SOAK_RUNS = [
  { run: 1, scenario: "green", seconds: 2.42 },
  { run: 2, scenario: "repaired", seconds: 5.03 },
  { run: 3, scenario: "green", seconds: 2.31 },
  { run: 4, scenario: "repaired", seconds: 4.71 },
  { run: 5, scenario: "green", seconds: 2.26 },
  { run: 6, scenario: "repaired", seconds: 4.55 },
  { run: 7, scenario: "green", seconds: 2.24 },
  { run: 8, scenario: "repaired", seconds: 4.49 },
  { run: 9, scenario: "green", seconds: 2.28 },
  { run: 10, scenario: "repaired", seconds: 4.6 },
] as const;

/** The compose file's `mem_limit` values, which are shares of a 1 GB host. */
export const MEMORY = {
  hostMb: 1024,
  services: [
    { name: "postgres", mb: 180 },
    { name: "worker", mb: 160 },
    { name: "api", mb: 128 },
    { name: "migrate", mb: 128 },
    { name: "redis", mb: 64 },
    { name: "nginx", mb: 32 },
  ],
  sandboxPeakMb: 256,
} as const;

export const TESTS = [
  { tier: "unit", needs: "nothing", count: 1485, seconds: 13 },
  { tier: "integration", needs: "PostgreSQL", count: 117, seconds: 13 },
  { tier: "docker", needs: "PostgreSQL + Docker", count: 28, seconds: 57 },
] as const;

export const TOTAL_TESTS = TESTS.reduce((sum, tier) => sum + tier.count, 0);

/** How long `make install && make test` takes from a fresh clone with nothing
 *  configured. Measured, including the skip for the frontend type-check that
 *  cannot run before `npm install`. */
export const FRESH_CLONE = { seconds: 18.1, passed: 1483, skipped: 1 } as const;
