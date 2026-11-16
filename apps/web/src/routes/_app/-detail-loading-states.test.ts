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
 */
import fs from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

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
      `${segment} page uses the shared skeleton, not h-64 + Loader2`,
      () => {
        for (const source of sources) {
          expect(source).not.toMatch(/justify-center h-64">\s*<Loader2/);
        }
      },
    );
  }
});
