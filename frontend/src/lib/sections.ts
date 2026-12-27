/** The page's sections, in order. The nav, the scroll spy and the document
 *  outline all read this, so they cannot disagree with each other. */
export const SECTIONS = [
  { id: "review", nav: "The review" },
  { id: "repair", nav: "The repair loop" },
  { id: "architecture", nav: "Architecture" },
  { id: "states", nav: "States" },
  { id: "safety", nav: "Safety" },
  { id: "cost", nav: "What it costs" },
  { id: "testing", nav: "Testing" },
] as const;

export type SectionId = (typeof SECTIONS)[number]["id"];

export const REPO_URL = "https://github.com/anuragchaubey1224/PR-Guard";
