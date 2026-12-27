import "./charts.css";

import { SOAK, SOAK_RUNS } from "../../data/measurements.ts";
import { Tooltip, useTooltip } from "./Tooltip.tsx";

const W = 1000;
const H = 260;
const PAD = { top: 16, right: 12, bottom: 34, left: 38 };
const PLOT_W = W - PAD.left - PAD.right;
const PLOT_H = H - PAD.top - PAD.bottom;

const Y_MAX = 6;
const TICKS = [0, 2, 4, 6];

/** Two series, assigned in fixed order and never cycled. Both are validated
 *  against this page's surface on the adjacent pairlist. */
const SERIES = {
  green: { fill: "var(--series-1)", label: "Suite passed as submitted" },
  repaired: { fill: "var(--series-2)", label: "Suite failed, patch verified" },
} as const;

const BAND = PLOT_W / SOAK_RUNS.length;
const BAR_W = Math.min(24, BAND - 14); // Capped at 24px; the band's leftover is air.

export function SoakChart() {
  const { tip, show, hide } = useTooltip();
  const slowest = Math.max(...SOAK_RUNS.map((run) => run.seconds));

  return (
    <div className="chart">
      <p className="chart__title">Ten reviews in a row</p>
      <p className="chart__sub">
        Alternating a passing suite with a failing-then-repaired one, against a real PostgreSQL and
        a real Docker daemon. The model and GitHub are replaced by scripts, so what is measured is
        this system rather than a provider's latency.
      </p>

      <svg className="chart__svg" viewBox={`0 0 ${W} ${H}`} role="img" aria-label={label()}>
        {TICKS.map((value) => {
          const y = PAD.top + PLOT_H - (value / Y_MAX) * PLOT_H;
          return (
            <g key={value}>
              <line className="grid-line" x1={PAD.left} y1={y} x2={W - PAD.right} y2={y} />
              <text className="tick" x={PAD.left - 8} y={y + 3} textAnchor="end">
                {value}s
              </text>
            </g>
          );
        })}

        {SOAK_RUNS.map((run, i) => {
          const series = SERIES[run.scenario];
          const height = (run.seconds / Y_MAX) * PLOT_H;
          const x = PAD.left + i * BAND + (BAND - BAR_W) / 2;
          const y = PAD.top + PLOT_H - height;
          return (
            <g key={run.run}>
              {/* A hit target wider than the mark: a 20px bar is easy to miss. */}
              <rect
                x={PAD.left + i * BAND}
                y={PAD.top}
                width={BAND}
                height={PLOT_H}
                fill="transparent"
                onMouseEnter={() =>
                  show({
                    x: ((x + BAR_W / 2) / W) * 100,
                    y: (y / H) * 100,
                    content: (
                      <>
                        <strong>Run {run.run}</strong> <span>{run.seconds.toFixed(2)}s</span>
                        <br />
                        <span>{series.label.toLowerCase()}</span>
                      </>
                    ),
                  })
                }
                onMouseLeave={hide}
              />
              {/* 4px rounded data-end, square at the baseline. */}
              <path
                d={roundedTop(x, y, BAR_W, height, 4)}
                fill={series.fill}
                pointerEvents="none"
              />
              {run.seconds === slowest ? (
                <text className="value-label" x={x + BAR_W / 2} y={y - 7} textAnchor="middle">
                  {run.seconds.toFixed(2)}s
                </text>
              ) : null}
              <text className="tick" x={x + BAR_W / 2} y={H - 14} textAnchor="middle">
                {run.run}
              </text>
            </g>
          );
        })}

        <line
          className="axis-line"
          x1={PAD.left}
          y1={PAD.top + PLOT_H}
          x2={W - PAD.right}
          y2={PAD.top + PLOT_H}
        />
        <text className="tick" x={PAD.left + PLOT_W / 2} y={H - 1} textAnchor="middle">
          RUN
        </text>
      </svg>

      <Tooltip tip={tip} />

      <div className="legend">
        {Object.values(SERIES).map((series) => (
          <span className="legend__item" key={series.label}>
            <span className="legend__swatch" style={{ background: series.fill }} />
            {series.label}
          </span>
        ))}
      </div>

      <details className="chart__table">
        <summary>Table view</summary>
        <table>
          <thead>
            <tr>
              <th scope="col">Run</th>
              <th scope="col">Path</th>
              <th scope="col">Seconds</th>
            </tr>
          </thead>
          <tbody>
            {SOAK_RUNS.map((run) => (
              <tr key={run.run}>
                <td>{run.run}</td>
                <td>{run.scenario}</td>
                <td>{run.seconds.toFixed(2)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </details>
    </div>
  );
}

/** A bar with its data-end rounded and its baseline square. */
function roundedTop(x: number, y: number, w: number, h: number, r: number): string {
  const radius = Math.min(r, h, w / 2);
  return [
    `M${x} ${y + h}`,
    `L${x} ${y + radius}`,
    `Q${x} ${y} ${x + radius} ${y}`,
    `L${x + w - radius} ${y}`,
    `Q${x + w} ${y} ${x + w} ${y + radius}`,
    `L${x + w} ${y + h}`,
    "Z",
  ].join(" ");
}

function label(): string {
  return (
    `Ten consecutive reviews. Runs on the passing path took a median of ` +
    `${SOAK.greenMedianSeconds} seconds; runs that proposed and verified a patch took a median ` +
    `of ${SOAK.repairedMedianSeconds} seconds. The slowest was ${SOAK.slowestSeconds} seconds.`
  );
}
