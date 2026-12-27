import "./Testing.css";

import { REPO_URL } from "../lib/sections.ts";
import { FRESH_CLONE, TESTS, TOTAL_TESTS } from "../data/measurements.ts";

const WIDEST = Math.max(...TESTS.map((tier) => tier.count));

export function Testing() {
  return (
    <>
      <table className="tiers">
        <thead>
          <tr>
            <th scope="col">Tier</th>
            <th scope="col">Needs</th>
            <th scope="col">Tests</th>
            <th scope="col">Time</th>
          </tr>
        </thead>
        <tbody>
          {TESTS.map((tier) => (
            <tr key={tier.tier}>
              <td>{tier.tier}</td>
              <td>{tier.needs}</td>
              <td>
                {tier.count.toLocaleString("en-GB")}
                <span
                  className="tier-bar"
                  style={{ width: `${(tier.count / WIDEST) * 100}%` }}
                  aria-hidden="true"
                />
              </td>
              <td>{tier.seconds}s</td>
            </tr>
          ))}
        </tbody>
        <tfoot>
          <tr>
            <td>total</td>
            <td />
            <td>{TOTAL_TESTS.toLocaleString("en-GB")}</td>
            <td>{TESTS.reduce((sum, tier) => sum + tier.seconds, 0)}s</td>
          </tr>
        </tfoot>
      </table>

      <div className="conventions">
        <div className="convention">
          <h4>A guard is proved by breaking it</h4>
          <p>
            Every test that protects something load-bearing — the signature check, the sandbox
            flags, the patch validator, the container cleanup — was verified by injecting the
            violation it describes and confirming that exact test failed. A guard that has never
            failed is a guard nobody has checked.
          </p>
        </div>
        <div className="convention">
          <h4>The tests assert about the real thing</h4>
          <p>
            The packaging tests parse the actual Dockerfile and compose file. The runbook tests
            execute the runbook's SQL against a migrated schema. This page's own claims are checked
            against the enum, the compose file and the files it names. Nothing asserts about a copy
            of the configuration kept in a fixture, because a copy drifts and then passes forever.
          </p>
        </div>
      </div>

      <div className="runit">
        <div className="runit__head">clone → passing suite, with no credentials and no services</div>
        <div className="runit__body">
          <div className="runit__cmd">git clone {REPO_URL.replace("https://", "")} &amp;&amp; cd PR-Guard</div>
          <div className="runit__cmd">make install</div>
          <div className="runit__cmd">make test</div>
          <div className="runit__out">
            {"  "}
            {FRESH_CLONE.passed.toLocaleString("en-GB")} passed, {FRESH_CLONE.skipped} skipped in{" "}
            {FRESH_CLONE.seconds}s
          </div>
          <div className="runit__note">
            {"  "}no .env, no database, no Docker, no model key
          </div>
        </div>
      </div>
    </>
  );
}
