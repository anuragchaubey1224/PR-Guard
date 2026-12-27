import "./StateBadge.css";

import { STATE_TONE, TONE_GLYPH, type JobState } from "../data/states.ts";

/**
 * A job state, always as glyph + name + colour.
 *
 * Never colour alone. The status palette is deliberately not separable by hue:
 * `good` against `critical` measures a CVD deutan separation of 4.0, which means
 * a red-green colourblind reader sees two indistinguishable dots. The glyph and
 * the word carry the meaning; the colour is the third channel, not the only one.
 */
export function StateBadge({ state, size = "md" }: { state: JobState; size?: "sm" | "md" }) {
  const tone = STATE_TONE[state];
  return (
    <span className="state-badge" data-tone={tone} data-size={size}>
      <span className="state-badge__glyph" aria-hidden="true">
        {TONE_GLYPH[tone]}
      </span>
      {state}
    </span>
  );
}
