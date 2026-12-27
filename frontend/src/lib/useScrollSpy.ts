import { useEffect, useState } from "react";

/**
 * Which section is currently being read.
 *
 * Driven by `IntersectionObserver` rather than by a scroll handler, because a
 * scroll handler fires on every frame and then has to measure the document,
 * which is the usual reason a nav like this makes a page feel heavy.
 *
 * The root margin pins the detection line near the top of the viewport: a
 * section counts as "current" once its heading reaches roughly where a reader's
 * eye is, not when its last pixel leaves the screen.
 */
export function useScrollSpy(ids: readonly string[]): string | null {
  const [active, setActive] = useState<string | null>(null);

  useEffect(() => {
    const seen = new Map<string, boolean>();

    const observer = new IntersectionObserver(
      (entries) => {
        for (const entry of entries) {
          seen.set(entry.target.id, entry.isIntersecting);
        }
        // The first section that is on screen, in document order -- so scrolling
        // up and scrolling down agree about which one is current.
        const current = ids.find((id) => seen.get(id)) ?? null;
        setActive(current);
      },
      { rootMargin: "-12% 0px -70% 0px", threshold: 0 },
    );

    for (const id of ids) {
      const element = document.getElementById(id);
      if (element) observer.observe(element);
    }

    return () => observer.disconnect();
  }, [ids]);

  return active;
}
