import { useState, type ReactNode } from "react";

export type TipState = { x: number; y: number; content: ReactNode } | null;

/**
 * One tooltip for a chart, positioned in the chart's own coordinate space.
 *
 * An HTML/SVG chart is interactive by default, so every chart on this page
 * ships a hover layer rather than leaving the values readable only from the
 * axis. Rendered as an absolutely positioned div over the SVG instead of inside
 * it, because SVG has no text wrapping and a tooltip that cannot wrap has to be
 * written to fit.
 */
export function useTooltip() {
  const [tip, setTip] = useState<TipState>(null);
  return { tip, show: setTip, hide: () => setTip(null) };
}

export function Tooltip({ tip }: { tip: TipState }) {
  if (!tip) return null;
  return (
    <div className="tip" role="status" style={{ left: `${tip.x}%`, top: `${tip.y}%` }}>
      {tip.content}
    </div>
  );
}
