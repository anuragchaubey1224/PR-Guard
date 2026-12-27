import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

// `base` is the repository name because this deploys to a GitHub Pages *project*
// site, served from `/PR-Guard/` rather than from the domain root. Getting this
// wrong produces a page that loads blank with 404s on every asset, which is the
// single most common way a Pages deployment fails.
export default defineConfig({
  // Hardcoded rather than read from the environment: `vite build --base=/`
  // already overrides it for a local preview, and reaching for `process.env`
  // here would pull Node's type definitions into a config that needs nothing
  // else from them.
  base: "/PR-Guard/",
  plugins: [react()],
  build: {
    outDir: "dist",
    // The site is one page of content with a few charts. A warning at 500 kB
    // would be noise; a warning at 250 kB is a real signal that something has
    // been pulled in that should not have been.
    chunkSizeWarningLimit: 250,
  },
});
