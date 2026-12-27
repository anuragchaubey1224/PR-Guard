import "./Comment.css";

import { useState } from "react";

import { VERDICTS, type Verdict } from "../data/comment.ts";
import { Glyph } from "./Chrome.tsx";

const TONE_VAR: Record<Verdict["tone"], string> = {
  good: "var(--good)",
  warning: "var(--warning)",
  critical: "var(--critical)",
};

// A glyph per tone, because the tab dots and the banner are colour-coded and the
// status palette is not separable by hue -- `good` against `critical` measures a
// CVD separation of 4.0. The tab carries its own words too.
const TONE_GLYPH: Record<Verdict["tone"], string> = {
  good: "✓",
  warning: "!",
  critical: "×",
};

function diffKind(line: string): "add" | "del" | "hunk" | "meta" | "context" {
  if (line.startsWith("+++") || line.startsWith("---")) return "meta";
  if (line.startsWith("@@")) return "hunk";
  if (line.startsWith("+")) return "add";
  if (line.startsWith("-")) return "del";
  return "context";
}

export function Comment() {
  const [active, setActive] = useState(0);
  const verdict = VERDICTS[active];
  if (!verdict) return null;

  return (
    <>
      <div className="verdicts" role="tablist" aria-label="What the comment says">
        {VERDICTS.map((item, i) => (
          <button
            key={item.id}
            role="tab"
            id={`verdict-tab-${item.id}`}
            aria-controls={`verdict-panel-${item.id}`}
            aria-selected={i === active}
            tabIndex={i === active ? 0 : -1}
            className="verdicts__tab"
            style={{ ["--tone" as string]: TONE_VAR[item.tone] }}
            onClick={() => setActive(i)}
          >
            <span className="verdicts__dot" aria-hidden="true" />
            {item.tab}
          </button>
        ))}
      </div>

      <article
        className="comment"
        role="tabpanel"
        id={`verdict-panel-${verdict.id}`}
        aria-labelledby={`verdict-tab-${verdict.id}`}
      >
        <header className="comment__head">
          <span className="comment__avatar" aria-hidden="true">
            <Glyph size={15} />
          </span>
          <span className="comment__who">prguard</span>
          <span className="comment__bot">bot</span>
          <span className="comment__when">commented just now</span>
        </header>

        <div className="comment__body">
          <div className="verdict-banner" style={{ ["--tone" as string]: TONE_VAR[verdict.tone] }}>
            <span className="verdict-banner__glyph" aria-hidden="true">
              {TONE_GLYPH[verdict.tone]}
            </span>
            <div>
              <p className="verdict-banner__headline">PRGuard: {verdict.headline}</p>
              <p className="verdict-banner__explanation">{verdict.explanation}</p>
            </div>
          </div>

          {verdict.findings.length > 0 ? (
            <section>
              <h4>What the review found</h4>
              <table className="findings">
                <thead>
                  <tr>
                    <th scope="col">Severity</th>
                    <th scope="col">Finding</th>
                  </tr>
                </thead>
                <tbody>
                  {verdict.findings.map((finding) => (
                    <tr key={finding.title}>
                      <td>
                        <span className="severity" data-level={finding.severity}>
                          {finding.severity}
                        </span>
                      </td>
                      <td>
                        <Ticked text={finding.title} />
                        <br />
                        {finding.detail}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </section>
          ) : null}

          {verdict.patch ? (
            <section>
              <h4>Suggested patch</h4>
              <div className="diff">
                {verdict.patch.lines.map((line, i) => (
                  <div className="diff__line" data-kind={diffKind(line)} key={i}>
                    {line}
                  </div>
                ))}
              </div>
            </section>
          ) : null}

          {verdict.noPatch ? (
            <section>
              <h4>Why there is no patch here</h4>
              <p className="no-patch">{verdict.noPatch}</p>
            </section>
          ) : null}

          <section>
            <h4>What happened</h4>
            <ul>
              {verdict.summary.map((line) => (
                <li key={line}>{line}</li>
              ))}
            </ul>
          </section>

          <div className="comment__footer">
            {verdict.footer.map((row) => (
              <div key={row.label}>
                <span>{row.label}</span>
                <span>{row.value}</span>
              </div>
            ))}
          </div>
        </div>

        <p className="comment__promise">
          <svg width="13" height="13" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true">
            <path d="M8 0L1.5 2.6v4.6c0 4 2.8 7.7 6.5 8.8 3.7-1.1 6.5-4.8 6.5-8.8V2.6L8 0zm0 1.6l5 2v3.6c0 3.2-2.1 6.2-5 7.2-2.9-1-5-4-5-7.2V3.6l5-2z" />
          </svg>
          <span>
            <strong>PRGuard does not push.</strong>{" "}
            {verdict.patch
              ? "Apply the patch yourself if you agree with it."
              : "It does not commit, merge or approve either — on any outcome."}
          </span>
        </p>
      </article>
    </>
  );
}

/** Renders the `backtick` spans in a finding title as code. */
function Ticked({ text }: { text: string }) {
  const parts = text.split("`");
  return (
    <>
      {parts.map((part, i) => (i % 2 ? <code key={i}>{part}</code> : <span key={i}>{part}</span>))}
    </>
  );
}
