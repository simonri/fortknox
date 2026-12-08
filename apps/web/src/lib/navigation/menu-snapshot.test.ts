// Fortknox: Accounted's src/lib/navigation/__tests__/menu-snapshot.test.ts, with its snapshot copied verbatim
// (__snapshots__/menu-snapshot.test.ts.snap, web_shell.delta.03). Every case waits for three owners, so both describe
// blocks are skipped (needs_stub) until they land:
// - the menu trees: reports' nav-v3 and nav-v2 (reports.web.07, reports.web.02), empty stubs today;
// - the server read path: Accounted's loadNavGateContext (lib/agent/ask/ui-map.ts, agent.api.16), which Fortknox's
//   dashboard context already resolves (api.web_shell.dashboard, GET /dashboard/context navGate);
// - the representative companies (tests/fixtures/representative-companies.ts, platform.knowledge.03) and their rows.
// Unskipping: load each company's navGate through the server read path, keep the helpers and snapshot names below,
// and run without -u: a diff is a visible change of the menu.

/**
 * The menu each representative company sees (tests/fixtures/
 * representative-companies.ts): the shell's areas and their rows (nav-v3.ts,
 * which the phone menu is drawn from too) and the v2 tree the assistant's UI
 * map still reads (nav-v2.ts), gated exactly as the app gates them, from the
 * company's database rows through the server read path the assistant's UI
 * map shares with the shell (loadNavGateContext).
 *
 * Written before the menu read the resolved capabilities object
 * (lib/modules/capabilities.ts) and kept byte-identical since: the packages
 * step changes how the menu decides, never what it shows. A diff here is a
 * visible change. Update the snapshot only when the menu itself changes (an
 * item added, moved or renamed), never to absorb a capabilities change.
 */
import { describe, expect, it } from "vitest";
import {
  NAV_V2_COMPANY,
  NAV_V2_TOP,
  type NavV2Item,
} from "@/components/dashboard/nav-v2";
import {
  areaCreate,
  areaItems,
  gateAreas,
  NAV_V3_AREAS,
} from "@/components/dashboard/nav-v3";
import {
  gateNavTree,
  type NavGateContext,
  passesNavGates,
} from "@/lib/navigation/nav-gates";
import { PortStub } from "@/lib/port-stub";

interface RepresentativeCompany {
  id: string;
  name: string;
}

/** tests/fixtures/representative-companies.ts (platform.knowledge.03). */
const REPRESENTATIVE_COMPANIES: RepresentativeCompany[] = [];

/**
 * The company's gates through the server read path (Accounted's loadNavGateContext over its rows; in Fortknox the
 * dashboard context's navGate), with the original's env pinned: Arkiv and Agenter on for the first company only, the
 * new Inkorg page and the agent picture for nobody, not self-hosted.
 */
async function loadNavGateContext(
  _company: RepresentativeCompany,
  _profile?: { profile_id: string; profile_version: number } | null,
): Promise<NavGateContext | null> {
  throw new PortStub("src/lib/agent/ask/ui-map.ts:loadNavGateContext");
}

function sidebar(ctx: NavGateContext): string[] {
  const line = (item: NavV2Item) =>
    item.sub && item.sub.length > 0
      ? `${item.href}: ${item.sub.map((s) => s.href).join(" ")}`
      : item.href;
  return [
    ...gateNavTree(NAV_V2_TOP, ctx),
    ...gateNavTree(NAV_V2_COMPANY, ctx),
  ].map(line);
}

/** The shell as the company sees it: one line per area that has a row left, its create route first when it has one. */
function areas(ctx: NavGateContext): string[] {
  return (
    gateAreas(NAV_V3_AREAS, (item) => passesNavGates(item, ctx))
      // Inställningar draws the settings sections; Byrå belongs to the byrå team, not to the company.
      .filter(
        (area) =>
          area.id !== "settings" &&
          area.id !== "byra" &&
          areaItems(area).length > 0,
      )
      .map(
        (area) =>
          `${area.id}${areaCreate(area) ? ` [+ ${areaCreate(area)?.href}]` : ""}: ${areaItems(
            area,
          )
            .map((item) => item.href)
            .join(" ")}`,
      )
  );
}

describe.skip("the menu of each representative company (needs_stub reports.web.07, agent.api.16, platform.knowledge.03)", () => {
  it.each(REPRESENTATIVE_COMPANIES.map((c) => [c.name, c] as const))(
    "%s",
    async (_name, company) => {
      const ctx = await loadNavGateContext(company);
      expect(ctx).not.toBeNull();
      if (!ctx) return;
      expect({
        areas: areas(ctx),
        assistantMap: sidebar(ctx),
      }).toMatchSnapshot();
    },
  );
});

/**
 * A company with a stored profile, through the same read path. Not
 * snapshots: the snapshots above pin every company without a stored profile,
 * which is every company that existed before profiles.
 */
describe.skip("the menu of a company with a stored profile (needs_stub reports.web.07, agent.api.16, platform.knowledge.03)", () => {
  async function menuWith(
    profile: { profile_id: string; profile_version: number } | null,
  ) {
    const ctx = await loadNavGateContext(REPRESENTATIVE_COMPANIES[0], profile);
    if (!ctx) throw new Error("no gates for the company");
    const hrefs = gateAreas(NAV_V3_AREAS, (item) => passesNavGates(item, ctx))
      .filter((area) => area.id !== "byra")
      .flatMap((area) => areaItems(area).map((item) => item.href));
    const assistantMap = [
      ...gateNavTree(NAV_V2_TOP, ctx),
      ...gateNavTree(NAV_V2_COMPANY, ctx),
    ].flatMap((item) => [item.href, ...(item.sub ?? []).map((s) => s.href)]);
    return { hrefs, assistantMap };
  }

  it("shows exactly the menu of no profile when Standard is stored", async () => {
    expect(
      await menuWith({ profile_id: "standard", profile_version: 1 }),
    ).toEqual(await menuWith(null));
  });

  it("leaves out the pages of the packages Aktiebolag utan anställda starts with off, and nothing else", async () => {
    const all = await menuWith(null);
    const narrowed = await menuWith({
      profile_id: "limited-company-no-employees",
      profile_version: 1,
    });
    const removed = all.hrefs.filter((href) => !narrowed.hrefs.includes(href));
    expect(narrowed.hrefs.every((href) => all.hrefs.includes(href))).toBe(true);
    expect(removed).toEqual(
      expect.arrayContaining(["/salary", "/salary/employees", "/assets"]),
    );
    for (const href of removed)
      expect(href).toMatch(/^\/(salary|assets|kassa|orders)/);
    expect(narrowed.hrefs).toEqual(
      expect.arrayContaining([
        "/invoices",
        "/supplier-invoices",
        "/payments",
        "/bookkeeping",
      ]),
    );
  });
});
