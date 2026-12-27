import { Architecture } from "./components/Architecture.tsx";
import { Colophon, Masthead, Section } from "./components/Chrome.tsx";
import { Hero } from "./components/Hero.tsx";
import { Comment } from "./components/Comment.tsx";
import { Cost } from "./components/Cost.tsx";
import { RepairLoop } from "./components/RepairLoop.tsx";
import { Safety } from "./components/Safety.tsx";
import { States } from "./components/States.tsx";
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

        <Section
          id="repair"
          eyebrow="02 — The repair loop"
          title="When the suite fails"
          lede={
            <p>
              A fix only counts if the suite says so. Everything below exists to keep the word
              “verified” honest — and to make the comment say so plainly when it is not.
            </p>
          }
        >
          <RepairLoop />
          <h3 className="subhead">What lands on the pull request</h3>
          <p className="subhead__note">
            One comment, whatever happened. These are the three it can post, in the words the
            formatter actually uses.
          </p>
          <Comment />
        </Section>

        <Section
          id="architecture"
          eyebrow="03 — Architecture"
          title="Six processes on one small host"
          lede={
            <p>
              The shape comes from the budget. A 1 GB machine cannot run a broker, a metrics
              process and two sandboxes, so it runs none of those — and the design is what is left
              once that is true.
            </p>
          }
        >
          <Architecture />
        </Section>

        <Section
          id="states"
          eyebrow="04 — States"
          title="Fifteen states, and why that many"
          lede={
            <p>
              A job's state is the thing every later query believes, so it is enforced where it
              cannot be argued with: an illegal transition is a failed conditional update, not a
              code review comment.
            </p>
          }
        >
          <States />
        </Section>

        <Section
          id="safety"
          eyebrow="05 — Safety"
          title="What it is not allowed to do"
          lede={
            <p>
              Each of these is a property with a test behind it, verified by breaking the thing it
              protects and confirming the exact test failed. A guard that has never failed is a
              guard nobody has checked.
            </p>
          }
        >
          <Safety />
        </Section>

        <Section
          id="cost"
          eyebrow="06 — What it costs"
          title="Measured, with the caveats"
          lede={
            <p>
              The design budgeted this host from estimates made before any of it existed. These are
              measurements that replaced them — and the two things they do not establish are on the
              page rather than in a footnote.
            </p>
          }
        >
          <Cost />
        </Section>

        {SECTIONS.filter(
          (section) =>
            !["review", "repair", "architecture", "states", "safety", "cost"].includes(section.id),
        ).map((section) => {
          const copy = PLACEHOLDER[section.id];
          if (!copy) return null;
          return <Section key={section.id} id={section.id} eyebrow={copy.eyebrow} title={copy.title} />;
        })}
      </main>
      <Colophon />
    </>
  );
}
