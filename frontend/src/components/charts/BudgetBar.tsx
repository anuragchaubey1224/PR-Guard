import "./charts.css";

import { MEMORY } from "../../data/measurements.ts";
import { Tooltip, useTooltip } from "./Tooltip.tsx";

const GAP = 2; // The surface gap. White does the separating, not a stroke.
const BAR_Y = 10;
const BAR_H = 24; // Capped: a bar is never thicker than this.
const W = 1000;

/** `migrate` runs to completion before the others start, so it is not part of
 *  what the host carries at steady state. */
const CONTROL_PLANE = MEMORY.services
  .filter((service) => service.name !== "migrate")
  .reduce((total, service) => total + service.mb, 0);

const SEGMENTS = [
  {
    key: "control plane",
    mb: CONTROL_PLANE,
    fill: "var(--series-1)",
    note: "postgres, worker, api, redis, nginx",
  },
  {
    key: "sandbox, at peak",
    mb: MEMORY.sandboxPeakMb,
    fill: "var(--series-2)",
    note: "one container, never two",
  },
  {
    key: "left over",
    mb: MEMORY.hostMb - CONTROL_PLANE - MEMORY.sandboxPeakMb,
    // Not a series colour: this segment is the absence of a service, and giving
    // it a hue would make nothing look like something.
    fill: "transparent",
    note: "less than one more sandbox",
  },
];

export function BudgetBar() {
  const { tip, show, hide } = useTooltip();
  let x = 0;

  return (
    <div className="chart">
      <p className="chart__title">The whole host, at peak</p>
      <p className="chart__sub">
        Each service's <code>mem_limit</code> from the compose file, plus one sandbox at its cap.
        The remainder is the reason there is never a second container.
      </p>

      <svg className="chart__svg" viewBox={`0 0 ${W} 78`} role="img" aria-label={label()}>
        {SEGMENTS.map((segment) => {
          const width = (segment.mb / MEMORY.hostMb) * W - GAP;
          const left = x;
          x += (segment.mb / MEMORY.hostMb) * W;
          return (
            <g key={segment.key}>
              <rect
                x={left}
                y={BAR_Y}
                width={Math.max(0, width)}
                height={BAR_H}
                rx="4"
                fill={segment.fill}
                stroke={segment.fill === "transparent" ? "var(--axis)" : "none"}
                strokeDasharray={segment.fill === "transparent" ? "3 3" : undefined}
                onMouseEnter={() =>
                  show({
                    x: ((left + width / 2) / W) * 100,
                    y: 0,
                    content: (
                      <>
                        <strong>{segment.key}</strong> <span>{segment.mb} MB</span>
                      </>
                    ),
                  })
                }
                onMouseLeave={hide}
              />
              {/* Direct labels under each segment: identity is never colour alone. */}
              <text className="value-label" x={left} y={BAR_Y + BAR_H + 20}>
                {segment.mb} MB
              </text>
              <text className="tick" x={left} y={BAR_Y + BAR_H + 36}>
                {segment.key}
              </text>
            </g>
          );
        })}
        <line className="axis-line" x1="0" y1={BAR_Y + BAR_H + 4} x2={W} y2={BAR_Y + BAR_H + 4} />
        <text className="tick" x={W} y={BAR_Y - 2} textAnchor="end">
          {MEMORY.hostMb} MB TOTAL
        </text>
      </svg>

      <Tooltip tip={tip} />

      <details className="chart__table">
        <summary>Table view</summary>
        <table>
          <thead>
            <tr>
              <th scope="col">Service</th>
              <th scope="col">mem_limit</th>
            </tr>
          </thead>
          <tbody>
            {MEMORY.services.map((service) => (
              <tr key={service.name}>
                <td>{service.name}</td>
                <td>{service.mb} MB</td>
              </tr>
            ))}
            <tr>
              <td>sandbox (peak, one only)</td>
              <td>{MEMORY.sandboxPeakMb} MB</td>
            </tr>
          </tbody>
        </table>
      </details>
    </div>
  );
}

function label(): string {
  return SEGMENTS.map((segment) => `${segment.key}: ${segment.mb} megabytes`).join("; ");
}
