/**
 * The subject of a source-pinning test Accounted keeps in src/app/(dashboard)/__tests__ (web_shell.delta.01): a
 * page or component of another module, read as text. Those suites assert on the page's source because vitest runs
 * them in `node`; their Fortknox ports read the same file at its Fortknox place.
 *
 * A Next page (`app/(dashboard)/salary/runs/[id]/page.tsx`) is its route file under routes/_app in any TanStack
 * file-route spelling; a component (`components/ui/record-header.tsx`) keeps its path. A suite waits, skipped,
 * while its subject is not ported or is still at the previous pin: each entry names the owner's chunk that brings it
 * to the f55bc8614 pin, and `waitingFor` drops the entry once the port's chunk ledger marks that chunk done, so the
 * suite runs from then on with no edit here (each owner chunk also has a stubs/web_shell.csv row naming its suites).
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

/** The port's chunk ledger (docs/port/manifest/chunks.csv), merged from every module's status file. */
const CHUNKS_CSV = path.resolve(
  WEB_SRC,
  "..",
  "..",
  "..",
  "docs",
  "port",
  "manifest",
  "chunks.csv",
);

/** RFC 4180 rows: quoted fields may hold commas, doubled quotes and line breaks (the notes column does). */
function parseCsv(text: string): string[][] {
  const rows: string[][] = [];
  let row: string[] = [];
  let field = "";
  let quoted = false;
  for (let i = 0; i < text.length; i++) {
    const ch = text[i];
    if (quoted) {
      if (ch === '"' && text[i + 1] === '"') {
        field += '"';
        i++;
      } else if (ch === '"') quoted = false;
      else field += ch;
    } else if (ch === '"') quoted = true;
    else if (ch === ",") {
      row.push(field);
      field = "";
    } else if (ch === "\n" || ch === "\r") {
      if (ch === "\r" && text[i + 1] === "\n") i++;
      row.push(field);
      rows.push(row);
      row = [];
      field = "";
    } else field += ch;
  }
  if (field !== "" || row.length > 0) {
    row.push(field);
    rows.push(row);
  }
  return rows;
}

let closed: ReadonlySet<string> | null = null;

/** The chunks the ledger marks done. Empty when it cannot be read, so every suite keeps waiting. */
function closedChunks(): ReadonlySet<string> {
  if (closed) return closed;
  try {
    const [header, ...rows] = parseCsv(fs.readFileSync(CHUNKS_CSV, "utf8"));
    const chunk = header.indexOf("chunk");
    const status = header.indexOf("status");
    closed = new Set(
      rows.filter((r) => r[status] === "done").map((r) => r[chunk]),
    );
  } catch {
    closed = new Set();
  }
  return closed;
}

/**
 * Whether the owner chunk has brought its subject to the f55bc8614 pin: the chunk is closed (`done`) in the ledger.
 * Closing the chunk is what un-skips the suites that wait on it, so the owner's own check runs them. Two chunks of
 * one module may share an entry as `web_shell.delta.04/.05`: both must be closed.
 */
export function ownerAtPin(ownerChunk: string): boolean {
  const [first, ...rest] = ownerChunk.split("/");
  const prefix = first.slice(0, first.lastIndexOf("."));
  const chunks = [first, ...rest.map((part) => `${prefix}${part}`)];
  return chunks.every((chunk) => closedChunks().has(chunk));
}

/**
 * Why a suite waits: each subject whose owner chunk has not closed yet, with that chunk. Empty once every owner is
 * done, and the suite runs from then on without an edit here.
 */
export function waitingFor(subjects: Record<string, string>): string[] {
  return Object.entries(subjects)
    .filter(([, owner]) => !ownerAtPin(owner))
    .map(([subject, owner]) => `${subject} (${owner})`);
}
