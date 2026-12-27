import "./Chrome.css";

import { useEffect, useState, type ReactNode } from "react";

import { REPO_URL, SECTIONS } from "../lib/sections.ts";
import { useScrollSpy } from "../lib/useScrollSpy.ts";

const SECTION_IDS = SECTIONS.map((section) => section.id);

/** The mark: a check inside a rounded square. A tick, because the one thing the
 *  system asserts is that something was verified. */
export function Glyph({ size = 22 }: { size?: number }) {
  return (
    <svg
      className="wordmark__glyph"
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill="none"
      aria-hidden="true"
      style={{ width: size, height: size }}
    >
      <rect x="0.75" y="0.75" width="22.5" height="22.5" rx="6.5" stroke="var(--border)" strokeWidth="1.5" />
      <path
        d="M6.75 12.3l3.4 3.45 7.1-7.5"
        stroke="var(--good)"
        strokeWidth="2.1"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  );
}

export function Masthead() {
  const active = useScrollSpy(SECTION_IDS);
  const [scrolled, setScrolled] = useState(false);

  useEffect(() => {
    const onScroll = () => setScrolled(window.scrollY > 8);
    onScroll();
    window.addEventListener("scroll", onScroll, { passive: true });
    return () => window.removeEventListener("scroll", onScroll);
  }, []);

  return (
    <header className="masthead" data-scrolled={scrolled}>
      <div className="shell masthead__inner">
        <a className="wordmark" href="#top">
          <Glyph />
          PRGuard
        </a>

        <nav className="nav" aria-label="Sections">
          {SECTIONS.map((section) => (
            <a
              key={section.id}
              className="nav__link"
              href={`#${section.id}`}
              aria-current={active === section.id ? "true" : undefined}
            >
              {section.nav}
            </a>
          ))}
        </nav>

        <div className="masthead__cta">
          <a className="button" href={REPO_URL} target="_blank" rel="noreferrer noopener">
            <svg width="15" height="15" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true">
              <path d="M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38 0-.19-.01-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94-.09-.23-.48-.94-.82-1.13-.28-.15-.68-.52-.01-.53.63-.01 1.08.58 1.23.82.72 1.21 1.87.87 2.33.66.07-.52.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15-.08-.2-.36-1.02.08-2.12 0 0 .67-.21 2.2.82.64-.18 1.32-.27 2-.27s1.36.09 2 .27c1.53-1.04 2.2-.82 2.2-.82.44 1.1.16 1.92.08 2.12.51.56.82 1.27.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48 0 1.07-.01 1.93-.01 2.2 0 .21.15.46.55.38A8.01 8.01 0 0016 8c0-4.42-3.58-8-8-8z" />
            </svg>
            Source
          </a>
        </div>
      </div>
    </header>
  );
}

export function Section({
  id,
  eyebrow,
  title,
  lede,
  children,
}: {
  id: string;
  eyebrow: string;
  title: string;
  lede?: ReactNode;
  children?: ReactNode;
}) {
  return (
    <section className="section" id={id} aria-labelledby={`${id}-title`}>
      <div className="shell">
        <p className="section__eyebrow">{eyebrow}</p>
        <h2 className="section__title" id={`${id}-title`}>
          {title}
        </h2>
        {lede ? <div className="section__lede">{lede}</div> : null}
        {children}
      </div>
    </section>
  );
}

export function Colophon() {
  return (
    <footer className="colophon">
      <div className="shell colophon__row">
        <p>
          Built by Anurag Chaubey. Every figure on this page is measured — the method and its
          caveats are in the repository.
        </p>
        <div className="colophon__links">
          <a href={REPO_URL} target="_blank" rel="noreferrer noopener">
            Repository
          </a>
          <a href={`${REPO_URL}/blob/main/deploy/RUNBOOK.md`} target="_blank" rel="noreferrer noopener">
            Runbook
          </a>
          <a href={`${REPO_URL}/blob/main/deploy/SECURITY.md`} target="_blank" rel="noreferrer noopener">
            Security
          </a>
        </div>
      </div>
    </footer>
  );
}
