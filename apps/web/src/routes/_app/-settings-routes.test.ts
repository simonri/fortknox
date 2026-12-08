import { createRouter } from "@tanstack/react-router";
import { describe, expect, it } from "vitest";
import { routeTree } from "@/routeTree.gen";

/**
 * Every settings path tenancy owns renders a page (Accounted's src/app/(dashboard)/settings/<section>/page.tsx): the
 * /settings redirect target, the settings rail's sections and the account danger zone's "Hantera" link (the
 * layout's legacy ?tab= map is gone at the f55bc8614 pin). A route missing from the tree would land these on the not-found page.
 */
const router = createRouter({ routeTree });
const routed = new Set(Object.keys(router.routesByPath));

// routes/_app/settings/index.tsx: redirect('/settings/company').
const SETTINGS_INDEX_TARGET = "/settings/company";

// components/settings/useSettingsNavItems.ts, the rail's tenancy sections.
const RAIL_SECTIONS = [
  "/settings/team",
  "/settings/brand",
  "/settings/company",
  "/settings/members",
  "/settings/bookkeeping",
  "/settings/fiscal-years",
  "/settings/tax",
  "/settings/salary",
  "/settings/templates",
  "/settings/invoicing",
  "/settings/connections",
];

// The 13 section pages of tenancy.web.01's pages.csv rows, plus the Skatteverket page the tax section links to.
const SECTION_PAGES = [
  "/settings/assistant",
  "/settings/bookkeeping",
  "/settings/brand",
  "/settings/company",
  "/settings/connections",
  "/settings/fiscal-years",
  "/settings/invoicing",
  "/settings/members",
  "/settings/salary",
  "/settings/skatteverket",
  "/settings/tax",
  "/settings/team",
  "/settings/templates",
];

describe("settings routes", () => {
  it("reads the route tree's full paths (an unrouted path is absent)", () => {
    expect(routed.has("/settings/backup")).toBe(true);
    expect(routed.has("/settings/not-a-section")).toBe(false);
  });

  it("routes the /settings redirect target", () => {
    expect(routed.has(SETTINGS_INDEX_TARGET)).toBe(true);
  });

  it.each(RAIL_SECTIONS)("routes the rail section %s", (path) => {
    expect(routed.has(path)).toBe(true);
  });

  it.each(SECTION_PAGES)("routes the section page %s", (path) => {
    expect(routed.has(path)).toBe(true);
  });

  it("routes AccountDangerZone's blockers_manage link", () => {
    expect(routed.has("/settings/company")).toBe(true);
  });
});

// tenancy.web.08's pages.csv rows (part 1): six settings pages and the byrå cockpit's Uppgifter.
const WEB_08_PAGES = [
  "/settings/anpassa",
  "/settings/attest",
  "/settings/bank-payments",
  "/settings/collections",
  "/settings/data-sharing",
  "/settings/pos",
  "/byra/tasks",
];

describe("tenancy.web.08 routes", () => {
  it.each(WEB_08_PAGES)("routes the page %s", (path) => {
    expect(routed.has(path)).toBe(true);
  });
});
