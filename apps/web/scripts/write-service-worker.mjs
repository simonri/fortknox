// Stamps the push-notification service worker (/sw.js) from public/sw.template.js with the brand name, as Accounted's
// scripts/inject-public-branding.mjs did before dev and build: the worker is a static file the bundler never sees,
// so build-time env inlining does not reach it. The dev server serves the same text (vite.config.ts); a build
// writes it next to index.html.
import fs from "node:fs";
import path from "node:path";

const TEMPLATE_PATH = path.resolve(
  import.meta.dirname,
  "../public/sw.template.js",
);
const PLACEHOLDER = "__NEXT_PUBLIC_BRANDING_APP_NAME__";

export function renderServiceWorker() {
  const name = process.env.FORTKNOX_BRANDING_APP_NAME || "Fortknox";
  return fs.readFileSync(TEMPLATE_PATH, "utf8").split(PLACEHOLDER).join(name);
}

if (import.meta.url === `file://${process.argv[1]}`) {
  const out = path.resolve(import.meta.dirname, "../dist/client/sw.js");
  fs.writeFileSync(out, renderServiceWorker());
  console.log(`[write-service-worker] wrote ${out}`);
}
