import "./Walkthrough.css";

import { useCallback, useEffect, useRef, useState } from "react";

import { LANES, PR, STAGES } from "../data/walkthrough.ts";
import { StateBadge } from "./StateBadge.tsx";

const ADVANCE_MS = 4200;

export function Walkthrough() {
  const [index, setIndex] = useState(0);
  const [playing, setPlaying] = useState(false);
  const tabs = useRef<(HTMLButtonElement | null)[]>([]);

  const stage = STAGES[index];

  const go = useCallback((next: number) => {
    setIndex(Math.max(0, Math.min(STAGES.length - 1, next)));
  }, []);

  // Auto-advance stops at the end rather than looping. A loop would mean a
  // reader who looks away comes back to a different stage with no way to tell
  // whether they have seen it.
  useEffect(() => {
    if (!playing) return;
    if (index >= STAGES.length - 1) {
      setPlaying(false);
      return;
    }
    const timer = window.setTimeout(() => setIndex((i) => i + 1), ADVANCE_MS);
    return () => window.clearTimeout(timer);
  }, [playing, index]);

  // Arrow-key navigation across the rail, which is the tablist pattern: the
  // roving focus lives on the selected tab.
  const onKeyDown = (event: React.KeyboardEvent) => {
    const moves: Record<string, number> = {
      ArrowDown: index + 1,
      ArrowRight: index + 1,
      ArrowUp: index - 1,
      ArrowLeft: index - 1,
      Home: 0,
      End: STAGES.length - 1,
    };
    const next = moves[event.key];
    if (next === undefined) return;
    event.preventDefault();
    setPlaying(false);
    const clamped = Math.max(0, Math.min(STAGES.length - 1, next));
    setIndex(clamped);
    tabs.current[clamped]?.focus();
  };

  if (!stage) return null;

  return (
    <>
      <div className="pr-card">
        <span className="pr-card__mark" aria-hidden="true">
          <svg width="15" height="15" viewBox="0 0 16 16" fill="currentColor">
            <path d="M7.177 3.073L9.573.677A.25.25 0 0110 .854v4.792a.25.25 0 01-.427.177L7.177 3.427a.25.25 0 010-.354zM3.75 2.5a.75.75 0 100 1.5.75.75 0 000-1.5zm-2.25.75a2.25 2.25 0 113 2.122v5.256a2.251 2.251 0 11-1.5 0V5.372A2.25 2.25 0 011.5 3.25zM11 2.5h-1V4h1a1 1 0 011 1v5.628a2.251 2.251 0 101.5 0V5A2.5 2.5 0 0011 2.5zm1 10.25a.75.75 0 111.5 0 .75.75 0 01-1.5 0zM3.75 12a.75.75 0 100 1.5.75.75 0 000-1.5z" />
          </svg>
        </span>
        <span className="pr-card__text">
          <span className="pr-card__title">{PR.title}</span>
          <span className="pr-card__meta">
            {PR.repository} #{PR.number} · {PR.author} · {PR.baseSha}…{PR.headSha}
          </span>
        </span>
        <span className="pr-card__demo">sample pull request</span>
      </div>

      <div className="walk">
        <div className="rail" role="tablist" aria-label="Stages of a review" aria-orientation="vertical">
          {STAGES.map((item, i) => (
            <button
              key={item.id}
              ref={(node) => {
                tabs.current[i] = node;
              }}
              role="tab"
              id={`stage-tab-${item.id}`}
              aria-controls={`stage-panel-${item.id}`}
              aria-selected={i === index}
              tabIndex={i === index ? 0 : -1}
              data-done={i < index}
              className="rail__step"
              onClick={() => {
                setPlaying(false);
                go(i);
              }}
              onKeyDown={onKeyDown}
            >
              <span className="rail__index" aria-hidden="true">
                {i < index ? "✓" : i + 1}
              </span>
              <span className="rail__body">
                <span className="rail__lane">{LANES[item.lane].label}</span>
                <span className="rail__title">{item.title}</span>
              </span>
            </button>
          ))}
        </div>

        <div
          className="stage"
          role="tabpanel"
          id={`stage-panel-${stage.id}`}
          aria-labelledby={`stage-tab-${stage.id}`}
          tabIndex={-1}
        >
          <div>
            <div className="stage__head">
              <h3 className="stage__title">{stage.title}</h3>
              <StateBadge state={stage.state} />
            </div>
            <p className="stage__summary">{stage.summary}</p>
          </div>

          <div className="log" aria-label={`Log output for ${stage.title}`}>
            {stage.log.map((line, i) => (
              <div
                className="log__line"
                key={`${stage.id}-${i}`}
                style={{ animationDelay: `${i * 90}ms` }}
              >
                <span className="log__time">{line.time}</span>
                <span className="log__text">{line.text}</span>
              </div>
            ))}
          </div>

          <div className="because">
            <span className="because__label">Why</span>
            <p className="because__text">{stage.because}</p>
          </div>
        </div>
      </div>

      <div className="transport">
        <button
          className="transport__button"
          onClick={() => {
            if (index >= STAGES.length - 1) go(0);
            setPlaying((p) => !p);
          }}
        >
          {playing ? (
            <>
              <svg width="11" height="11" viewBox="0 0 12 12" fill="currentColor" aria-hidden="true">
                <rect x="2" y="1.5" width="2.8" height="9" rx="0.8" />
                <rect x="7.2" y="1.5" width="2.8" height="9" rx="0.8" />
              </svg>
              Pause
            </>
          ) : (
            <>
              <svg width="11" height="11" viewBox="0 0 12 12" fill="currentColor" aria-hidden="true">
                <path d="M3 1.9c0-.5.5-.8 1-.6l6 3.9c.4.3.4.9 0 1.1l-6 3.9c-.5.3-1 0-1-.6V1.9z" />
              </svg>
              {index >= STAGES.length - 1 ? "Replay" : "Play"}
            </>
          )}
        </button>

        <button
          className="transport__button"
          onClick={() => {
            setPlaying(false);
            go(index - 1);
          }}
          disabled={index === 0}
        >
          Back
        </button>
        <button
          className="transport__button"
          onClick={() => {
            setPlaying(false);
            go(index + 1);
          }}
          disabled={index === STAGES.length - 1}
        >
          Next
        </button>

        <div
          className="transport__progress"
          role="progressbar"
          aria-valuemin={1}
          aria-valuemax={STAGES.length}
          aria-valuenow={index + 1}
          aria-label="Stage"
        >
          <div className="transport__bar" style={{ width: `${((index + 1) / STAGES.length) * 100}%` }} />
        </div>

        <span className="transport__count">
          {String(index + 1).padStart(2, "0")} / {STAGES.length}
        </span>
      </div>
    </>
  );
}
