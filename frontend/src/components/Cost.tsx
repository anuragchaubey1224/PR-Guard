import "./Cost.css";

import { SOAK } from "../data/measurements.ts";
import { BudgetBar } from "./charts/BudgetBar.tsx";
import { SoakChart } from "./charts/SoakChart.tsx";

/** The finding that matters most, and the one a chart would flatter: nothing
 *  grew. Four constants are a stat strip, not a plot. */
const GROWTH = [
  { value: `${SOAK.residentGrowthMib.toFixed(1)} MiB`, label: "Resident growth across the settled runs" },
  { value: String(SOAK.containersLeft), label: "Containers left behind" },
  { value: String(SOAK.workspacesLeft), label: "Workspace directories left behind" },
  { value: String(SOAK.descriptorsSettled), label: "File descriptors, flat from run three" },
];

export function Cost() {
  return (
    <>
      <div className="growth" style={{ marginBottom: "var(--space-5)" }}>
        {GROWTH.map((cell) => (
          <div className="growth__cell" key={cell.label}>
            <p className="growth__value">
              {cell.value}
              <span className="growth__tick" aria-hidden="true">
                ✓
              </span>
            </p>
            <p className="growth__label">{cell.label}</p>
          </div>
        ))}
      </div>

      <div className="cost__charts">
        <SoakChart />
        <BudgetBar />
      </div>

      <div className="caveats">
        <div className="caveat">
          <h4>The resident figure is not the worker's footprint</h4>
          <p>
            {SOAK.peakResidentMib} MiB is the peak of a <em>pytest</em> process that also holds the
            test harness, the fixtures and a second database pool. The worker container is given
            160 MB, and the figure to check against that is the container's own, from{" "}
            <code>docker stats</code> on the host. What the soak does establish is the shape: the
            agent graph, the Docker client and a sandbox's worth of captured output fit under 200
            MiB.
          </p>
        </div>
        <div className="caveat">
          <h4>The durations are from a laptop, not the host</h4>
          <p>
            arm64, local SSD, an idle CPU. The deployment host is a shared amd64 instance — expect
            these to be slower there, and expect the dependency stage, which the soak replaces with
            an empty tree, to dominate any real pull request that declares dependencies.
          </p>
        </div>
      </div>
    </>
  );
}
