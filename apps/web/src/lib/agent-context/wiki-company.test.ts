/**
 * What decides where an address of the wiki ends for a company: the two
 * switches, and the installation's extensions as the caller names them.
 *
 * Port of Accounted's src/lib/agent-context/__tests__/wiki-company.test.ts. The switches are the menu's gates in GET
 * /dashboard/context here; that each gate follows its own variable is services/api's
 * tests/web_shell/test_nav_rollouts.py.
 */
import { describe, expect, it } from "vitest";
import type { DashboardContext } from "@/lib/dashboard/context";
import { wikiCompany } from "./wiki-company";

const WITH_CONNECTION: ReadonlySet<string> = new Set(["mcp-server", "stripe"]);
const WITHOUT_CONNECTION: ReadonlySet<string> = new Set(["stripe"]);

const company = (navGate: Record<string, boolean> = {}) =>
  ({
    shell: "company",
    companyId: "aaaaaaaa-0000-4000-8000-000000000001",
    navGate,
  }) as unknown as DashboardContext;
const noCompany = (shell: "no_company" | "stale_company") =>
  ({
    shell,
    companyId: null,
    navGate: { agentPictureEnabled: true, arkivBrainEnabled: true },
  }) as unknown as DashboardContext;

describe("wikiCompany", () => {
  it("has neither the picture nor Fakta while the switches are unset", () => {
    for (const gate of [
      undefined,
      { agentPictureEnabled: false, arkivBrainEnabled: false },
    ]) {
      expect(wikiCompany(company(gate), WITH_CONNECTION)).toEqual({
        picture: false,
        facts: false,
        agentConnection: true,
      });
    }
  });

  it("reads the picture and Fakta each from its own switch", () => {
    expect(
      wikiCompany(company({ agentPictureEnabled: true }), WITH_CONNECTION),
    ).toEqual({ picture: true, facts: false, agentConnection: true });
    expect(
      wikiCompany(company({ arkivBrainEnabled: true }), WITH_CONNECTION),
    ).toEqual({ picture: false, facts: true, agentConnection: true });
  });

  it("has the agent connection where the installation is built with the MCP server extension, whatever the switches say", () => {
    const on = company({ agentPictureEnabled: true });
    expect(wikiCompany(on, WITH_CONNECTION).agentConnection).toBe(true);
    expect(wikiCompany(on, WITHOUT_CONNECTION).agentConnection).toBe(false);
    expect(wikiCompany(on, new Set<string>()).agentConnection).toBe(false);
    // The picture's switch is the company's; the connection is the installation's.
    expect(wikiCompany(on, WITHOUT_CONNECTION).picture).toBe(true);
  });

  it("has nothing without a company", () => {
    expect(wikiCompany(noCompany("no_company"), WITH_CONNECTION)).toEqual({
      picture: false,
      facts: false,
      agentConnection: true,
    });
    expect(wikiCompany(noCompany("stale_company"), WITHOUT_CONNECTION)).toEqual(
      { picture: false, facts: false, agentConnection: false },
    );
  });
});
