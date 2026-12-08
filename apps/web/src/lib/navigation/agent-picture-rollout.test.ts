// Fortknox: Accounted's src/lib/navigation/__tests__/agent-picture-rollout.test.ts, the Agenter area half. navRollouts
// is the server's in Fortknox (api.web_shell.nav_rollouts, which the dashboard context hands the shell as navGate), so
// its describe block ("navRollouts: the agent picture") is ported to services/api/src/api/tests/web_shell/
// test_nav_rollouts.py. Here each case spells out the two flags navRollouts answers for the env the original stubbed:
// agentPictureEnabled (AGENT_PICTURE_COMPANY_IDS names the company, or is *) and assistantChatEnabled (on while
// ASSISTANT_CHAT_ENABLED is unset or on, or while some company keeps the chat). The Agenter area is reports' nav-v3
// (reports.web.07), an empty stub until reports lands: every case is it.fails (needs_stub) and must pass, with the mark
// removed, once the tree is ported.

/**
 * The agent picture into the shell's Agenter area: the menu and the
 * assistant's map of it read the same answer, and a company outside the
 * switch keeps the menu it had.
 */
import { describe, expect, it } from "vitest";
import {
  areaCreate,
  areaItems,
  gateAreas,
  NAV_V3_AREAS,
} from "@/components/dashboard/nav-v3";
import { type NavGateContext, passesNavGates } from "./nav-gates";

interface Rollouts {
  /** navRollouts' agentPictureEnabled: the company is in AGENT_PICTURE_COMPANY_IDS (or it is *). */
  agentPicture: boolean;
  /** navRollouts' assistantChatEnabled: the chat is on, or some company keeps it. */
  chat: boolean;
}

/**
 * A company with the Agenter page and Arkiv's reading on, so every row of the
 * area has its other gates open, and every other rollout off (no env set).
 * `agentConnection`: the installation has the MCP server extension.
 */
function shell(rollouts: Rollouts, agentConnection = true): NavGateContext {
  return {
    entityType: "aktiebolag",
    surface: { hidden: [], notForLegalForm: [] },
    dimensionsEnabled: false,
    salesOrdersEnabled: false,
    quotesEnabled: true,
    hasWebshop: false,
    hasMileage: false,
    hasExpenseClaims: false,
    hasPosSales: false,
    arkivEnabled: false,
    inkorgV2Enabled: false,
    bookingScreenEnabled: false,
    autogiroEnabled: false,
    signingEnabled: false,
    bolagetEnabled: false,
    bolagetMoneyEnabled: false,
    commitmentsEnabled: false,
    companyQuestionsEnabled: false,
    agentPictureEnabled: rollouts.agentPicture,
    assistantChatEnabled: rollouts.chat,
    arkivBrainEnabled: true,
    agentsEnabled: true,
    mcpExtensionEnabled: agentConnection,
    capabilities: ["ai"],
    hiddenNavHrefs: new Set(),
  };
}

function agentsMenu(rollouts: Rollouts, agentConnection = true) {
  const ctx = shell(rollouts, agentConnection);
  const area = gateAreas(NAV_V3_AREAS, (item) =>
    passesNavGates(item, ctx),
  ).find((a) => a.id === "agents")!;
  return {
    create: areaCreate(area)?.href,
    groups: area.groups.map((g) => [
      g.labelKey ?? null,
      g.items.map((item) => item.href),
    ]),
    rows: areaItems(area).map((item) => item.href),
  };
}

describe("the Agenter area", () => {
  it.fails("is unchanged for a company outside the switch (needs_stub reports.web.07)", () => {
    // AGENT_PICTURE_COMPANY_IDS names another company.
    expect(agentsMenu({ agentPicture: false, chat: true })).toEqual({
      create: "/settings/api",
      groups: [
        ["v3_group_steer", ["/rules", "/skills"]],
        [
          "v3_group_knowledge",
          ["/wiki", "/wiki?view=map", "/wiki?view=facts", "/wiki?view=memory"],
        ],
        [null, ["/chat"]],
      ],
      rows: [
        "/rules",
        "/skills",
        "/wiki",
        "/wiki?view=map",
        "/wiki?view=facts",
        "/wiki?view=memory",
        "/chat",
      ],
    });
  });

  it.fails("is Koppla en agent, Kontext and Bokföringsregler with no group label where the picture is on, then Chatt while the chat is on (needs_stub reports.web.07)", () => {
    expect(agentsMenu({ agentPicture: true, chat: true })).toEqual({
      create: "/settings/api",
      groups: [
        [null, ["/wiki", "/rules"]],
        [null, ["/chat"]],
      ],
      rows: ["/wiki", "/rules", "/chat"],
    });
  });

  it.fails("keeps Chatt by the chat switch alone where the picture is on (needs_stub reports.web.07)", () => {
    // ASSISTANT_CHAT_ENABLED unset and on: the row is there.
    expect(agentsMenu({ agentPicture: true, chat: true }).rows).toEqual([
      "/wiki",
      "/rules",
      "/chat",
    ]);
    // Switched off with no company keeping the chat: the row goes, and the group with it.
    expect(agentsMenu({ agentPicture: true, chat: false })).toEqual({
      create: "/settings/api",
      groups: [[null, ["/wiki", "/rules"]]],
      rows: ["/wiki", "/rules"],
    });
  });

  it.fails("has the picture's row only where the installation has the agent connection, as Koppla en agent does (needs_stub reports.web.07)", () => {
    expect(agentsMenu({ agentPicture: true, chat: true }, true)).toMatchObject({
      create: "/settings/api",
      rows: ["/wiki", "/rules", "/chat"],
    });
    // Without it there is nothing to connect and no picture of what a connected agent gets: Bokföringsregler stays.
    const without = agentsMenu({ agentPicture: true, chat: true }, false);
    expect(without.create).toBeUndefined();
    expect(without.rows).toEqual(["/rules", "/chat"]);
    expect(without.groups).toEqual([
      [null, ["/rules"]],
      [null, ["/chat"]],
    ]);
  });

  it.fails("keeps the row for every company while some company keeps the chat, with the picture on or off (needs_stub reports.web.07)", () => {
    // ASSISTANT_CHAT_ENABLED=false, ASSISTANT_CHAT_COMPANY_IDS names another company: navRollouts still answers true.
    expect(agentsMenu({ agentPicture: true, chat: true }).rows).toEqual([
      "/wiki",
      "/rules",
      "/chat",
    ]);
    expect(agentsMenu({ agentPicture: false, chat: true }).rows).toContain(
      "/chat",
    );
  });

  it.fails("keeps Chatt by the chat switch alone for a company outside the switch (needs_stub reports.web.07)", () => {
    expect(agentsMenu({ agentPicture: false, chat: true }).rows).toContain(
      "/chat",
    );
    expect(agentsMenu({ agentPicture: false, chat: false }).rows).toEqual([
      "/rules",
      "/skills",
      "/wiki",
      "/wiki?view=map",
      "/wiki?view=facts",
      "/wiki?view=memory",
    ]);
  });
});
