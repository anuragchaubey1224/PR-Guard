import { Colophon, Masthead, Section } from "./components/Chrome.tsx";
import { Hero } from "./components/Hero.tsx";
import { Walkthrough } from "./components/Walkthrough.tsx";
import { SECTIONS } from "./lib/sections.ts";

/** Sections that are not built yet still appear, so the nav and the scroll spy
 *  are exercised from the first commit rather than from the last. */
const PLACEHOLDER: Record<string, { eyebrow: string; title: string }> = {
  review: { eyebrow: "01 — The review", title: "What happens when a pull request opens" },
  repair: { eyebrow: "02 — The repair loop", title: "When the suite fails" },
  architecture: { eyebrow: "03 — Architecture", title: "Six processes on one small host" },
  states: { eyebrow: "04 — States", title: "Fifteen states, and why that many" },
  safety: { eyebrow: "05 — Safety", title: "What it is not allowed to do" },
  cost: { eyebrow: "06 — What it costs", title: "Measured, with the caveats" },
  testing: { eyebrow: "07 — Testing", title: "How this repository is tested" },
};

export function App() {
  return (
    <>
      <a className="skip-link" href="#main">
        Skip to content
      </a>
      <Masthead />
      <main id="main">
        <Hero />
        <Section
          id="review"
          eyebrow="01 — The review"
          title="What happens when a pull request opens"
          lede={
            <p>
              Ten stages, in order, with what each one logs. The pull request is invented; everything
              that describes the system — the states, the flags, the metric names, the order — is read
              off the implementation.
            </p>
          }
        >
          <Walkthrough />
        </Section>

        {SECTIONS.filter((section) => section.id !== "review").map((section) => {
          const copy = PLACEHOLDER[section.id];
          if (!copy) return null;
          return <Section key={section.id} id={section.id} eyebrow={copy.eyebrow} title={copy.title} />;
        })}
      </main>
      <Colophon />
    </>
  );
}
