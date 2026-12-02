/**
 * The subject of a source-pinning test Accounted keeps in src/app/(dashboard)/__tests__ (web_shell.delta.01): a
 * page or component of another module, read as text. Those suites assert on the page's source because vitest runs
 * them in `node`; their Fortknox ports read the same file at its Fortknox place.
 *
 * A Next page (`app/(dashboard)/salary/runs/[id]/page.tsx`) is its route file under routes/_app in any TanStack
 * file-route spelling; a component (`components/ui/record-header.tsx`) keeps its path. A suite waits, skipped,
 * while its subject is not ported or is still at the previous pin: `waitingFor` names the owner's chunk that brings
 * it to the f55bc8614 pin and deletes the entry, and the suite runs from then on.
 */
import fs from "node:fs";
import path from "node:path";

/** The route files that may carry a Next segment's page (as -detail-loading-states.test.ts spells them). */
function routeFileCandidates(segment: string): string[] {
  const parts = segment
    .split("/")
    .map((part) => part.replace(/^\[(.+)\]$/, "$$$1"));
  const out = new Set<string>();
  for (const base of [parts.join("/"), parts.join(".")]) {
    for (const ext of [".tsx", ".ts"]) {
      out.add(`${base}${ext}`);
      out.add(`${base}/index${ext}`);
      out.add(`${base}/route${ext}`);
    }
  }
  return [...out];
}

const WEB_SRC = path.resolve(__dirname, "..", "..");
const APP = path.resolve(__dirname);
const DASHBOARD_PAGE = /^app\/\(dashboard\)\/(.+)\/page\.tsx$/;

/** The Fortknox file of an Accounted path under src/, or null while it has none. */
export function subjectFile(accountedPath: string): string | null {
  const page = accountedPath.match(DASHBOARD_PAGE);
  const candidates = page
    ? routeFileCandidates(page[1]).map((rel) => path.join(APP, rel))
    : [path.join(WEB_SRC, accountedPath)];
  return candidates.find((file) => fs.existsSync(file)) ?? null;
}

/** The subject's source, or "" while it has no Fortknox file. */
export function subjectSource(accountedPath: string): string {
  const file = subjectFile(accountedPath);
  return file ? fs.readFileSync(file, "utf8") : "";
}

/**
 * Why a suite waits: the owner chunk of each subject that is not at the f55bc8614 pin yet. Empty once every subject
 * is there.
 */
export function waitingFor(subjects: Record<string, string>): string[] {
  return Object.entries(subjects).map(
    ([subject, owner]) => `${subject} (${owner})`,
  );
}
