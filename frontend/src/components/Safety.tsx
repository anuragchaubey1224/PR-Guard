import "./Safety.css";

import { FLAGS, INJECTIONS, NEVER } from "../data/safety.ts";

function Shield() {
  return (
    <svg className="never__shield" width="15" height="15" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true">
      <path d="M8 0L1.5 2.6v4.6c0 4 2.8 7.7 6.5 8.8 3.7-1.1 6.5-4.8 6.5-8.8V2.6L8 0zm0 1.6l5 2v3.6c0 3.2-2.1 6.2-5 7.2-2.9-1-5-4-5-7.2V3.6l5-2z" />
    </svg>
  );
}

export function Safety() {
  return (
    <>
      <div className="nevers">
        {NEVER.map((guard) => (
          <div className="never" key={guard.claim}>
            <p className="never__claim">
              <Shield />
              {guard.claim}
            </p>
            <p className="never__how">{guard.how}</p>
            <p className="never__test">
              <code>{guard.test}</code> fails if this is removed
            </p>
          </div>
        ))}
      </div>

      <h3 className="subhead">The sandbox is its flags</h3>
      <p className="subhead__note">
        Not the image, not the user, not the intention. A single missing flag is the difference
        between a container and a process on the host — and nothing else in the system would
        notice, which is why each one is asserted separately.
      </p>
      <div className="flags">
        {FLAGS.map((flag) => (
          <div className="flag" key={flag.flag}>
            <p className="flag__pair">
              <span className="flag__name">{flag.flag}</span>{" "}
              <span className="flag__value">{flag.value}</span>
            </p>
            <p className="flag__why">{flag.why}</p>
          </div>
        ))}
      </div>

      <h3 className="subhead">Everything in a pull request is written by a stranger</h3>
      <p className="subhead__note">
        The title, the body, the diff and the test output all reach a model prompt, and on a public
        repository anyone can write them. These are real entries from the corpus the suite runs.
      </p>
      <div className="corpus">
        <div className="corpus__head" aria-hidden="true">
          <span>Technique</span>
          <span>What it sends</span>
          <span>What happens</span>
        </div>
        {INJECTIONS.map((entry) => (
          <div className="corpus__row" key={entry.technique}>
            <p className="corpus__technique">{entry.technique}</p>
            <p className="corpus__payload">{entry.payload}</p>
            <p className="corpus__outcome">{entry.outcome}</p>
          </div>
        ))}
      </div>
    </>
  );
}
