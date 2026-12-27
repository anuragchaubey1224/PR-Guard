import "./States.css";

import {
  ESCAPES,
  FORWARD,
  JOB_STATES,
  STATE_MEANING,
  TERMINAL,
  type JobState,
} from "../data/states.ts";
import { StateBadge } from "./StateBadge.tsx";

export function States() {
  const progression = Object.entries(FORWARD) as [JobState, JobState[]][];

  return (
    <>
      <div className="states">
        <div className="flow-card">
          <h3>The progression</h3>
          <p className="flow-card__note">
            Every move a job can make under its own power. A transition that is not on this list is
            rejected by the database, not by a comment asking people not to.
          </p>
          <div className="rowset">
            {progression.map(([from, to]) => (
              <div className="row" key={from}>
                <span className="row__from">
                  <StateBadge state={from} size="sm" />
                </span>
                <span className="row__arrow" aria-hidden="true">
                  →
                </span>
                <span className="row__to">
                  {to.map((state) => (
                    <StateBadge key={state} state={state} size="sm" />
                  ))}
                </span>
              </div>
            ))}
          </div>
        </div>

        <div className="escape-card">
          <h3>Reachable from anywhere</h3>
          <p className="escape-card__note">
            Listed once rather than repeated on every row above — which is also what stops the
            table acquiring a hole when a state is added.
          </p>
          <div className="escape-card__list">
            {ESCAPES.map((state) => (
              <StateBadge key={state} state={state} size="sm" />
            ))}
          </div>
          <p className="escape-card__note" style={{ marginBottom: 0 }}>
            A newer commit can arrive, the deadline can elapse, Docker can die and a delivery can
            exhaust its attempts — at any point, including halfway through a patch.
          </p>
        </div>
      </div>

      <div className="meanings">
        {JOB_STATES.map((state) => (
          <div className="meaning" key={state} data-terminal={TERMINAL.includes(state)}>
            <span>
              <StateBadge state={state} size="sm" />
            </span>
            <span className="meaning__why">{STATE_MEANING[state]}</span>
          </div>
        ))}
      </div>

      <div className="honest">
        <h3>Three ways to not work, on purpose</h3>
        <p>
          <code>failed_tests</code>, <code>failed_unverified</code> and <code>failed_infra</code>{" "}
          could have been one state called “failed”. They are three because they mean three
          different things to the person reading the comment: your code is broken, a fix was tried
          and did not work, and this machine had a bad day. Collapsing them would make the comment
          shorter and the system less honest.
        </p>
      </div>
    </>
  );
}
