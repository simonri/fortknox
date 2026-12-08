/**
 * Port of Accounted's src/components/__tests__/fetched-api-routes-exist.test.ts (web_shell.delta.01).
 *
 * Every literal `/api/...` path a component fetches has a route file.
 *
 * The year-end wizard's enskild firma step fetched
 * /api/bookkeeping/fiscal-periods/[id]/ef-declaration for months while no
 * such route existed: every owner saw "Kunde inte ladda EF-deklaration" and
 * nothing in CI noticed, because a fetch path is only a string. This pins the
 * string to the file tree. An interpolated segment (`${id}`) matches any
 * segment, a trailing interpolation glued to a segment (`candidates${qs}`) is
 * read as a query suffix, and paths built in a variable first are not seen.
 *
 * Fortknox: a component calls the API with `apiFetch("/path")` (Accounted's path without `/api`, lib/extensions/
 * api-fetch.ts) or, where a port kept it, `fetch("/api/path")`. There is no route file tree to read: a path is a
 * route when Accounted has it (docs/port/manifest/routes.csv, generated from the pinned tree's route files, whether
 * or not its module has been ported yet) or the Fortknox API serves it (services/api/openapi.json, for the routes
 * the port added, such as GET /dashboard/context).
 */
import fs from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

const SRC = path.resolve(__dirname, "..");
const REPO = path.resolve(SRC, "..", "..", "..");
const WILDCARD = "\u0000";

function walk(
  dir: string,
  keep: (file: string) => boolean,
  out: string[] = [],
): string[] {
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    if (entry.name === "node_modules" || entry.name === "__tests__") continue;
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) walk(full, keep, out);
    else if (keep(entry.name)) out.push(full);
  }
  return out;
}

/** Accounted's route patterns as segment lists without the `api` prefix, e.g. ['invoices', '[id]', 'send']. */
function accountedRoutes(): string[][] {
  const csv = fs.readFileSync(
    path.join(REPO, "docs", "port", "manifest", "routes.csv"),
    "utf8",
  );
  return csv
    .split("\n")
    .slice(1)
    .map((line) => line.split(",")[0])
    .filter((url) => url.startsWith("/api/"))
    .map((url) => url.slice("/api".length).split("/").filter(Boolean));
}

/** The Fortknox API's paths, `{param}` spelled as Accounted's `[param]`. */
function fortknoxRoutes(): string[][] {
  const spec = JSON.parse(
    fs.readFileSync(path.join(REPO, "services", "api", "openapi.json"), "utf8"),
  ) as { paths: Record<string, unknown> };
  return Object.keys(spec.paths).map((p) =>
    p
      .split("/")
      .filter(Boolean)
      .map((segment) => segment.replace(/^\{(.+)\}$/, "[$1]")),
  );
}

const ROUTES: string[][] = [...accountedRoutes(), ...fortknoxRoutes()];

/**
 * The first argument of every `apiFetch(` whose argument is a string or template literal starting with /, and of
 * every `fetch(` starting with /api/ (returned without the /api prefix). Interpolations become WILDCARD; nested
 * braces and template literals inside an interpolation are skipped whole.
 */
function fetchedPaths(source: string): string[] {
  const out: string[] = [];
  const opener = /\b(apiFetch\(\s*([`'"])\/|fetch\(\s*([`'"])\/api\/)/g;
  let match: RegExpExecArray | null = opener.exec(source);
  while (match) {
    const quote = match[2] ?? match[3];
    // At the path's leading slash: /api/ for a fetch, the route's own for apiFetch.
    let i = match.index + match[0].length - (match[3] ? "/api/".length : 1);
    let literal = "";
    while (i < source.length && source[i] !== quote) {
      if (quote === "`" && source[i] === "$" && source[i + 1] === "{") {
        let depth = 1;
        i += 2;
        while (i < source.length && depth > 0) {
          if (source[i] === "{") depth++;
          else if (source[i] === "}") depth--;
          i++;
        }
        literal += WILDCARD;
        continue;
      }
      literal += source[i];
      i++;
    }
    out.push(match[3] ? literal.slice("/api".length) : literal);
    match = opener.exec(source);
  }
  return out;
}

/**
 * The source without its comments: the Fortknox ports name the call they replaced in a comment
 * (`fetch('/api/...') goes through apiFetch`), which is no fetch.
 */
function withoutComments(source: string): string {
  return source.replace(/\/\*[\s\S]*?\*\//g, "").replace(/^\s*\/\/.*$/gm, "");
}

/** Segments of a fetched path, with the query string and a glued trailing interpolation dropped. */
function toSegments(fetched: string): string[] {
  const segments = fetched.split("?")[0].split("/").filter(Boolean);
  return segments.map((segment, index) => {
    if (segment === WILDCARD || !segment.includes(WILDCARD)) return segment;
    const prefix = segment.slice(0, segment.indexOf(WILDCARD));
    return index === segments.length - 1 && prefix ? prefix : WILDCARD;
  });
}

function routeMatches(route: string[], segments: string[]): boolean {
  for (let i = 0; i < route.length; i++) {
    const part = route[i];
    if (part.startsWith("[[...")) return true;
    if (part.startsWith("[...")) return segments.length > i;
    if (i >= segments.length) return false;
    if (part.startsWith("[") || segments[i] === WILDCARD) continue;
    if (part !== segments[i]) return false;
  }
  return route.length === segments.length;
}

describe("component fetches", () => {
  it("only call /api/ paths that have a route file", () => {
    const missing: string[] = [];
    let checked = 0;
    for (const file of walk(
      path.join(SRC, "components"),
      (name) => /\.tsx?$/.test(name) && !/\.test\.tsx?$/.test(name),
    )) {
      for (const fetched of fetchedPaths(
        withoutComments(fs.readFileSync(file, "utf8")),
      )) {
        checked++;
        const segments = toSegments(fetched);
        if (!ROUTES.some((route) => routeMatches(route, segments))) {
          missing.push(
            // biome-ignore lint/suspicious/noTemplateCurlyInString: the text a template literal shows, as a string, is the point.
            `${path.relative(SRC, file)}: ${fetched.replaceAll(WILDCARD, "${...}")}`,
          );
        }
      }
    }
    expect(missing).toEqual([]);
    // The scan really ran: components fetch several hundred literal paths.
    expect(checked).toBeGreaterThan(300);
  });

  it("sees the fetches it is meant to check", () => {
    expect(ROUTES.length).toBeGreaterThan(100);
    expect(
      fetchedPaths(
        // biome-ignore lint/suspicious/noTemplateCurlyInString: the text a template literal shows, as a string, is the point.
        'fetch(`/api/invoices/${id}/send?x=${a ? `b` : "c"}`, { method: "POST" })',
      ),
    ).toEqual([`/invoices/${WILDCARD}/send?x=${WILDCARD}`]);
    expect(
      // biome-ignore lint/suspicious/noTemplateCurlyInString: the text a template literal shows, as a string, is the point.
      fetchedPaths('apiFetch(`/parties/${id}/enrich`, { method: "POST" })'),
    ).toEqual([`/parties/${WILDCARD}/enrich`]);
    expect(
      toSegments(`/parties/${WILDCARD}/enrich/candidates${WILDCARD}`),
    ).toEqual(["parties", WILDCARD, "enrich", "candidates"]);
    expect(
      routeMatches(
        ["invoices", "[id]", "send"],
        ["invoices", WILDCARD, "send"],
      ),
    ).toBe(true);
    expect(
      routeMatches(
        ["bookkeeping", "fiscal-periods", "[id]", "lock"],
        ["bookkeeping", "fiscal-periods", WILDCARD, "nope"],
      ),
    ).toBe(false);
  });
});
