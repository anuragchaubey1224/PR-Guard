import "./RepairLoop.css";

const STEPS = [
  {
    what: "The suite fails",
    detail: "A real failure, captured with its output. Nothing is asked of a model yet.",
  },
  {
    what: "A model is asked why",
    detail: "It answers whether this is repairable and says why, inside a fence it cannot close.",
  },
  {
    what: "A patch is validated",
    detail: "Parsed, and every path checked: inside the export, and not a test file.",
  },
  {
    what: "The suite runs again",
    detail: "On a copy, in a fresh sandbox. Passing here is the only thing that counts as fixed.",
  },
];

/** The three failure classes, and what each one costs. From the plan's taxonomy. */
const BUDGET = [
  {
    tone: "var(--warning)",
    tag: "deterministic",
    lead: "Consumes an attempt.",
    rest: "The code is wrong in a way that is reproducible. Three attempts, then the comment says it was not fixed.",
  },
  {
    tone: "var(--critical)",
    tag: "infrastructure",
    lead: "Consumes no attempt.",
    rest: "Docker died, the registry timed out. Counted separately and bounded separately, because it says nothing about the code.",
  },
  {
    tone: "var(--neutral)",
    tag: "policy",
    lead: "Terminal, and reported honestly.",
    rest: "The only patch available would have edited a test, or escaped the export. No attempt is spent pretending otherwise.",
  },
];

export function RepairLoop() {
  return (
    <div className="loop">
      <div className="loop__steps">
        {STEPS.map((step, i) => (
          <div className="loop__step" key={step.what}>
            <span className="loop__n">STEP {i + 1}</span>
            <p className="loop__what">{step.what}</p>
            <p className="loop__detail">{step.detail}</p>
          </div>
        ))}
      </div>

      <div className="budget">
        <h3>Not every failure costs an attempt</h3>
        <div className="budget__rows">
          {BUDGET.map((row) => (
            <div className="budget__row" key={row.tag} style={{ ["--tone" as string]: row.tone }}>
              <span className="budget__tag">{row.tag}</span>
              <p className="budget__text">
                <strong>{row.lead}</strong> {row.rest}
              </p>
            </div>
          ))}
        </div>
      </div>
    </div>
  );
}
