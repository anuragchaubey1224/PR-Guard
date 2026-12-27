import "./Architecture.css";

import { MEMORY } from "../data/measurements.ts";

type Node = { x: number; w: number; title: string; sub: string; edge?: boolean };

const ROW_Y = 150;
const ROW_H = 62;

/** The control plane, left to right in the order a delivery moves through it.
 *  The memory figures are the compose file's own `mem_limit` values. */
const PIPELINE: Node[] = [
  { x: 200, w: 92, title: "nginx", sub: `${mb("nginx")} MB`, edge: true },
  { x: 316, w: 104, title: "API", sub: `${mb("api")} MB` },
  { x: 444, w: 124, title: "PostgreSQL", sub: `${mb("postgres")} MB` },
  { x: 592, w: 96, title: "Redis", sub: `${mb("redis")} MB` },
  { x: 712, w: 104, title: "worker", sub: `${mb("worker")} MB` },
];

function mb(name: string): number {
  return MEMORY.services.find((service) => service.name === name)?.mb ?? 0;
}

/** What the long-running services reserve between them. `migrate` is excluded:
 *  it runs to completion before the others start and is gone by steady state. */
function controlPlaneMb(): number {
  return MEMORY.services
    .filter((service) => service.name !== "migrate")
    .reduce((total, service) => total + service.mb, 0);
}

const FLOWS: { from: number; to: number }[] = [
  { from: 0, to: 1 },
  { from: 1, to: 2 },
  { from: 2, to: 3 },
  { from: 3, to: 4 },
];

export function Architecture() {
  return (
    <>
      <div className="arch">
        <svg
          className="arch__svg"
          viewBox="0 0 880 400"
          role="img"
          aria-label="A signed webhook from GitHub reaches nginx, then the API, which writes the job and its outbox row to PostgreSQL in one transaction. A dispatcher hands claimed rows to Redis and the worker takes one job at a time, starting one ephemeral sandbox container with no network. One comment returns to GitHub; nothing is ever pushed."
        >
          <defs>
            <marker id="arrow" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="7" markerHeight="7" orient="auto">
              <path d="M0 1l6 3-6 3z" fill="var(--axis)" />
            </marker>
            <marker id="arrow-data" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="7" markerHeight="7" orient="auto">
              <path d="M0 1l6 3-6 3z" fill="var(--series-1)" fillOpacity="0.6" />
            </marker>
          </defs>

          {/* The host. Everything inside it is one 1 GB machine. */}
          <rect className="arch-zone" x="176" y="100" width="688" height="276" rx="10" />
          <text className="arch-zone__label" x="192" y="120">
            THE HOST · {MEMORY.hostMb / 1024} GB
          </text>

          {/* GitHub, outside it. */}
          <rect className="arch-node arch-node--edge" x="20" y="150" width="120" height="90" rx="8" />
          <text className="arch-node__title" x="80" y="188" textAnchor="middle">
            GitHub
          </text>
          <text className="arch-node__sub" x="80" y="206" textAnchor="middle">
            the only client
          </text>

          {/* In. */}
          <path className="arch-flow arch-flow--data" markerEnd="url(#arrow-data)" d="M140 182 L194 182" />
          <text className="arch-flow__label" x="167" y="170" textAnchor="middle">
            signed
          </text>

          {PIPELINE.map((node) => (
            <g key={node.title}>
              <rect
                className={`arch-node${node.edge ? " arch-node--edge" : ""}`}
                x={node.x}
                y={ROW_Y}
                width={node.w}
                height={ROW_H}
                rx="7"
              />
              <text className="arch-node__title" x={node.x + node.w / 2} y={ROW_Y + 27} textAnchor="middle">
                {node.title}
              </text>
              <text className="arch-node__sub" x={node.x + node.w / 2} y={ROW_Y + 44} textAnchor="middle">
                {node.sub}
              </text>
            </g>
          ))}

          {FLOWS.map((flow) => {
            const a = PIPELINE[flow.from];
            const b = PIPELINE[flow.to];
            if (!a || !b) return null;
            const x1 = a.x + a.w;
            const x2 = b.x - 6;
            return (
              <path
                key={`${flow.from}-${flow.to}`}
                className="arch-flow"
                markerEnd="url(#arrow)"
                d={`M${x1} 181 L${x2} 181`}
              />
            );
          })}

          {/* The sandbox, below the worker: the only place a pull request's own code runs. */}
          <rect className="arch-zone arch-zone--sandbox" x="556" y="256" width="288" height="100" rx="10" />
          <text className="arch-zone__label" x="572" y="276">
            EPHEMERAL · ONE AT A TIME
          </text>
          <rect className="arch-node" x="576" y="286" width="248" height="54" rx="7" />
          <text className="arch-node__title" x="700" y="308" textAnchor="middle">
            sandbox
          </text>
          <text className="arch-node__sub" x="700" y="326" textAnchor="middle">
            --network none · {MEMORY.sandboxPeakMb} MB · cap_drop ALL
          </text>
          <path className="arch-flow" markerEnd="url(#arrow)" d="M764 212 L764 280" />

          {/* Out: one comment, and nothing else. */}
          <path
            className="arch-flow arch-flow--data"
            markerEnd="url(#arrow-data)"
            d="M764 150 L764 62 L80 62 L80 144"
          />
          <text className="arch-flow__label" x="420" y="52" textAnchor="middle">
            one comment — never a commit, a push, a merge or an approval
          </text>
        </svg>
      </div>

      <div className="arch-notes">
        <div className="arch-note">
          <h4>Only three paths are reachable</h4>
          <p>
            nginx serves <code>/webhooks/github</code> and the two health probes as exact matches,
            and returns 404 for everything else. Nothing else on the host publishes a port.
          </p>
        </div>
        <div className="arch-note">
          <h4>The queue can be rebuilt from the database</h4>
          <p>
            The request commits the job and its outbox row together and returns 202. A dispatcher
            claims rows with <code>SKIP LOCKED</code>, so Redis is a buffer rather than the record.
          </p>
        </div>
        <div className="arch-note">
          <h4>One container, globally</h4>
          <p>
            A semaphore the worker holds, not a per-job limit. A second sandbox would be another{" "}
            {MEMORY.sandboxPeakMb} MB on top of the {controlPlaneMb()} MB the control plane already
            has reserved — which is more than this host has left.
          </p>
        </div>
      </div>
    </>
  );
}
