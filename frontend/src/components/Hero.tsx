import "./Hero.css";

import { REPO_URL } from "../lib/sections.ts";
import { SOAK, TOTAL_TESTS } from "../data/measurements.ts";

type Stat = {
  value: string;
  unit?: string;
  label: string;
  note: string;
};

const STATS: Stat[] = [
  {
    value: SOAK.greenMedianSeconds.toFixed(1),
    unit: "s",
    label: "A review when the suite passes",
    note: "median of 5",
  },
  {
    value: SOAK.repairedMedianSeconds.toFixed(1),
    unit: "s",
    label: "A review that proposes a verified fix",
    note: "median of 5",
  },
  {
    value: String(SOAK.containersLeft),
    label: "Containers left behind after ten reviews",
    note: "counted, not assumed",
  },
  {
    value: TOTAL_TESTS.toLocaleString("en-GB"),
    label: "Tests across three tiers",
    note: "all passing",
  },
];

export function Hero() {
  return (
    <div className="hero" id="top">
      <div className="shell hero__inner">
        <p className="hero__badge">
          <span className="hero__badge-dot" aria-hidden="true" />
          Autonomous PR review and self-healing CI
        </p>

        <h1 className="hero__title">
          It reviews the pull request, fixes what it can, and <em>never pushes</em>.
        </h1>

        <p className="hero__lede">
          A pull request opens. PRGuard runs its test suite in a container with no network, and
          if the suite fails it asks a model for a patch, applies that patch to a copy, and runs
          the suite again. Then it posts one comment saying exactly what happened — including
          when the fix could not be verified.
        </p>

        <div className="hero__actions">
          <a className="button button--primary" href="#review">
            See a review, step by step
            <svg width="14" height="14" viewBox="0 0 16 16" fill="none" aria-hidden="true">
              <path
                d="M3 8h10M9 4l4 4-4 4"
                stroke="currentColor"
                strokeWidth="1.6"
                strokeLinecap="round"
                strokeLinejoin="round"
              />
            </svg>
          </a>
          <a className="button" href={REPO_URL} target="_blank" rel="noreferrer noopener">
            Read the source
          </a>
        </div>

        <dl className="stats">
          {STATS.map((stat) => (
            <div className="stat" key={stat.label}>
              <dt className="sr-only">{stat.label}</dt>
              <dd className="stat__value">
                {stat.value}
                {stat.unit ? <span className="stat__unit">{stat.unit}</span> : null}
              </dd>
              <p className="stat__label" aria-hidden="true">
                {stat.label}
              </p>
              <p className="stat__note">{stat.note}</p>
            </div>
          ))}
        </dl>
      </div>
    </div>
  );
}
