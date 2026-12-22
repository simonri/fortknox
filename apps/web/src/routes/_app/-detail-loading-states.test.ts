/**
 * Port of Accounted's src/app/(dashboard)/__tests__/detail-loading-states.test.ts.
 *
 * Every [id] detail segment ships a route-level loading state, and its client page no longer collapses into the bare
 * centred spinner while it fetches: the route fallback and the page's own fallback share one silhouette
 * (components/common/DetailPageSkeleton), so opening a row never flashes three unrelated layouts.
 *
 * PLAN 4.7: Next's loading.tsx becomes the route's pendingComponent, and page.tsx becomes the route file. A segment is
 * found under any TanStack file-route spelling (`customers/$id.tsx`, `customers/$id/index.tsx`,
 * `customers/$id/route.tsx`, `customers.$id.tsx`). Segments whose route file has not landed yet are skipped: their
 * owner modules (parties, invoicing, bookkeeping, purchasing, salary) port them, and the case runs from then on.
 * web_shell.delta.01 brought it to the f55bc8614 pin: the bare spinner is SpinnerIcon there, and the register lists
 * share ListPageSkeleton.
 */
import fs from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";
import { ownerAtPin } from "./-source-pins";

const APP = path.resolve(__dirname);
const DETAIL_SEGMENTS = [
  "customers/[id]",
  "invoices/[id]",
  "invoices/[id]/edit",
  "invoices/[id]/credit",
  "bookkeeping/[id]",
  "supplier-invoices/[id]",
  "suppliers/[id]",
  "articles/[id]",
  "salary/runs/[id]",
];
const LIST_SEGMENTS = [
  "customers",
  "invoices",
  "quotes",
  "suppliers",
  "articles",
  "supplier-invoices",
];

/** The route files that may carry a Next segment's page and loading state, in TanStack's file-route spellings. */
export function routeFileCandidates(segment: string): string[] {
  const parts = segment
    .split("/")
    .map((part) => part.replace(/^\[(.+)\]$/, "$$$1"));
  const nested = parts.join("/");
  const flat = parts.join(".");
  const out = new Set<string>();
  for (const base of [nested, flat]) {
    for (const ext of [".tsx", ".ts"]) {
      out.add(`${base}${ext}`);
      out.add(`${base}/index${ext}`);
      out.add(`${base}/route${ext}`);
    }
  }
  return [...out];
}

function routeSources(segment: string): string[] {
  return routeFileCandidates(segment)
    .map((rel) => path.join(APP, rel))
    .filter((file) => fs.existsSync(file))
    .map((file) => fs.readFileSync(file, "utf8"));
}

describe("route file candidates", () => {
  it("spells a Next dynamic segment as TanStack's $param", () => {
    expect(routeFileCandidates("invoices/[id]/edit")).toEqual(
      expect.arrayContaining([
        "invoices/$id/edit.tsx",
        "invoices/$id/edit/index.tsx",
        "invoices/$id/edit/route.tsx",
        "invoices.$id.edit.tsx",
      ]),
    );
  });
});

describe("detail and list segments have a route-level loading state", () => {
  for (const segment of [...DETAIL_SEGMENTS, ...LIST_SEGMENTS]) {
    const sources = routeSources(segment);
    it.skipIf(sources.length === 0)(
      `${segment} route sets pendingComponent (loading.tsx)`,
      () => {
        expect(
          sources.some((source) => /\bpendingComponent\s*:/.test(source)),
        ).toBe(true);
      },
    );
  }
});

describe("detail pages do not gate on the bare centred spinner", () => {
  for (const segment of DETAIL_SEGMENTS) {
    const sources = routeSources(segment);
    it.skipIf(sources.length === 0)(
      `${segment} page uses the shared skeleton, not h-64 + SpinnerIcon`,
      () => {
        // Loader2 too: a page ported before the icon set moved to Heroicons draws the same bare spinner with it.
        for (const source of sources) {
          expect(source).not.toMatch(
            /justify-center h-64">\s*<(SpinnerIcon|Loader2)/,
          );
        }
      },
    );
  }
});

// The register lists paint the one list silhouette (ListPageSkeleton) for
// their route fallback: eight hand-drawn copies of it had drifted apart.
//
// Fortknox: each list's loading.tsx was ported at the previous pin; the owner's delta chunk named here brings it to
// the f55bc8614 pin (ListPageSkeleton), and the case runs once that chunk closes (./-source-pins.ts ownerAtPin).
// A route may name the component itself as its pendingComponent instead of rendering it in JSX.
const LIST_LOADING_AT_PREVIOUS_PIN: Record<string, string> = {
  customers: "parties.delta.01",
  suppliers: "parties.delta.01",
  articles: "parties.delta.01",
  invoices: "invoicing.delta.01",
  "supplier-invoices": "purchasing.delta.01",
  transactions: "banking.delta.01",
  bookkeeping: "bookkeeping.delta.01",
  salary: "salary.delta.01",
};

describe("register lists share the list silhouette", () => {
  for (const segment of [
    "customers",
    "suppliers",
    "articles",
    "invoices",
    "supplier-invoices",
    "transactions",
    "bookkeeping",
    "salary",
  ]) {
    const sources = routeSources(segment);
    const owner = LIST_LOADING_AT_PREVIOUS_PIN[segment];
    it.skipIf(
      sources.length === 0 || (owner !== undefined && !ownerAtPin(owner)),
    )(
      `${segment} route's pendingComponent (loading.tsx) renders ListPageSkeleton`,
      () => {
        expect(
          sources.some((source) =>
            /<ListPageSkeleton|\bpendingComponent\s*:\s*ListPageSkeleton\b/.test(
              source,
            ),
          ),
        ).toBe(true);
      },
    );
  }
});
