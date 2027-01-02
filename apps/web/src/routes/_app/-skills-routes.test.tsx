// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  type AnyRoute,
  createMemoryHistory,
  createRootRoute,
  createRoute,
  createRouter,
  RouterProvider,
} from "@tanstack/react-router";
import { cleanup, render, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  createItemHref,
  ownItemHref,
  rulesSegment,
} from "@/components/skills/data";
import type { ItemKind } from "@/components/skills/hues";
import { knowledgeItemParam } from "@/lib/agent-context/wiki-views";
import type { DashboardContext } from "@/lib/dashboard/context";

/**
 * Port of Accounted's src/app/(dashboard)/skills/__tests__/pages.test.ts: /skills and /skills/$id with and without the
 * agent picture. With the picture, /skills and a knowledge item's address lead to the picture with its Kunskap row open,
 * and an own item's pages (the page that adds one, an own flow, own knowledge or an own analysis) answer whatever the
 * Agenter page's own switch says. Without the picture, and for every other id, both pages answer by the Agenter page's
 * switch alone.
 *
 * Accounted's test named the companies in AGENT_PICTURE_COMPANY_IDS and AGENTS_PAGE_COMPANY_IDS; the API reads those
 * (tests/agent/test_company_skills.py) and the pages get its answer in the dashboard context. The installation has the
 * agent connection (the MCP server extension) unless a case takes it away.
 *
 * /skills/granskning had no test of its own there; its cases are Fortknox's.
 */
const mocks = vi.hoisted(() => ({
  context: vi.fn(),
  apiFetch: vi.fn(),
  replace: vi.fn(),
  detail: vi.fn(),
  list: vi.fn(),
  queue: vi.fn(),
  extensions: new Set<string>(),
}));
vi.mock("@/lib/dashboard/use-dashboard-context", () => ({
  useDashboardContext: () => mocks.context(),
}));
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch: mocks.apiFetch }));
vi.mock("@/lib/extensions/enabled-extensions", () => ({
  ENABLED_EXTENSION_IDS: mocks.extensions,
}));
vi.mock("@/lib/navigation/redirect", async () => {
  const { useEffect } = await import("react");
  return {
    useReplaceRedirect: (to: string | null | undefined) => {
      useEffect(() => {
        if (to) mocks.replace(to);
      }, [to]);
    },
  };
});
vi.mock("@/components/skills/SkillsPage", () => ({
  SkillsPage: (props: unknown) => {
    mocks.list(props);
    return <div>the list</div>;
  },
}));
vi.mock("@/components/skills/InstructionDetail", () => ({
  InstructionDetail: (props: unknown) => {
    mocks.detail(props);
    return <div>the item</div>;
  },
}));
vi.mock("@/components/skills/ReviewQueue", () => ({
  ReviewQueue: (props: unknown) => {
    mocks.queue(props);
    return <div>the queue</div>;
  },
}));

const { Route: IndexRoute } = await import("@/routes/_app/skills/index");
const { Route: ItemRoute } = await import("@/routes/_app/skills/$id");
const { Route: ReviewRoute } = await import("@/routes/_app/skills/granskning");

const root = createRootRoute({
  notFoundComponent: () => <div>not found</div>,
  errorComponent: () => <div>failed</div>,
});
const app = createRoute({ getParentRoute: () => root, id: "_app" });
const pages = (
  [
    [IndexRoute, "/skills/"],
    [ReviewRoute, "/skills/granskning"],
    [ItemRoute, "/skills/$id"],
  ] as unknown as [AnyRoute, string][]
).map(([route, path]) =>
  route.update({ id: path, path, getParentRoute: () => app } as never),
);
const routeTree = root.addChildren([app.addChildren(pages)]);

type Answer = "list" | "item" | "queue" | "not found" | "failed" | "redirect";
const TEXTS: Record<string, Answer> = {
  "the list": "list",
  "the item": "item",
  "the queue": "queue",
  "not found": "not found",
  failed: "failed",
};

/** What the address answers in the browser. */
async function open(href: string): Promise<Answer> {
  cleanup();
  mocks.replace.mockClear();
  const router = createRouter({
    routeTree,
    history: createMemoryHistory({ initialEntries: [href] }),
  });
  const page = render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <RouterProvider router={router as never} />
    </QueryClientProvider>,
  ).container;
  return waitFor(() => {
    const answer = TEXTS[page.textContent ?? ""];
    if (answer) {
      expect(mocks.replace).not.toHaveBeenCalled();
      return answer;
    }
    expect(mocks.replace).toHaveBeenCalledTimes(1);
    expect(page.textContent).toBe("");
    return "redirect";
  });
}

const itemPage = (id: string) => open(`/skills/${id}`);
const leadsTo = async (href: string) => {
  expect(await open(href), href).toBe("redirect");
  return mocks.replace.mock.lastCall?.[0];
};

const OWN_ID = "11111111-1111-4111-8111-111111111111";
/** The three kinds of page an own item has, as their address segments. */
const OWN_ITEM_PAGES = ["ny", `own-${OWN_ID}`, `egen.${OWN_ID}`];
/** Ids that are not an own item's page: a curated flow, an analysis, a shared item and an unknown one. */
const OTHER_PAGES = [
  "bookkeep",
  "analys.kassaprognos",
  "community.some-item",
  "granskning-x",
];

/** GET /dashboard/context, as far as the pages read it. */
function company(agentsEnabled: boolean, agentPictureEnabled?: boolean) {
  mocks.context.mockReturnValue({
    shell: "company",
    companyId: "company-1",
    user: { id: "user-1" },
    navGate: { agentsEnabled, agentPictureEnabled },
  } as unknown as DashboardContext);
}

async function opensItself(id: string, segment = id) {
  expect(await itemPage(id), id).toBe("item");
  expect(mocks.detail).toHaveBeenLastCalledWith({ segment });
}

async function answersByTheSwitch(ids: readonly string[], agents: boolean) {
  for (const id of ids) {
    if (agents) await opensItself(id);
    else expect(await itemPage(id), id).toBe("not found");
  }
}

beforeEach(() => {
  vi.clearAllMocks();
  mocks.extensions.clear();
  mocks.extensions.add("mcp-server");
  vi.spyOn(console, "error").mockImplementation(() => {});
  vi.spyOn(console, "warn").mockImplementation(() => {});
});
afterEach(cleanup);

describe.each([
  ["the Agenter page open", true],
  ["the Agenter page closed", false],
])("with the agent picture on and %s", (_name, agents) => {
  beforeEach(() => company(agents, true));

  it("/skills leads to the picture with Kunskap open", async () => {
    expect(await leadsTo("/skills")).toBe("/wiki?view=knowledge");
  });

  it("a knowledge item leads to the picture with that folder open", async () => {
    expect(await leadsTo("/skills/kunskap.horizontal.swedish-vat")).toBe(
      "/wiki?view=knowledge&item=horizontal.swedish-vat",
    );
    // The segment as the browser may send it.
    expect(await leadsTo("/skills/kunskap.modifier.holding%2Dab")).toBe(
      "/wiki?view=knowledge&item=modifier.holding-ab",
    );
  });

  it("names the item as the catalogue spelled its address", () => {
    for (const id of [
      "horizontal/swedish-vat",
      "vertical/restaurang",
      "modifier/holding-ab",
    ]) {
      expect(rulesSegment(id)).toBe(`kunskap.${knowledgeItemParam(id)}`);
    }
  });

  it("the page that adds an own item, an own flow and own knowledge open their own page", async () => {
    for (const id of OWN_ITEM_PAGES) await opensItself(id);
    // The segment as the browser may send it.
    await opensItself(`egen%2E${OWN_ID}`, `egen.${OWN_ID}`);
  });

  it("opens the pages the links to an own item are built with", async () => {
    const kinds: ItemKind[] = ["workflow", "rules", "analysis"];
    for (const href of [
      ...kinds.map((kind) => createItemHref("/skills", kind)),
      ...kinds.map((kind) => ownItemHref("/skills", `own/${OWN_ID}`, kind)),
    ]) {
      expect(await open(href), href).toBe("item");
    }
  });

  it("every other id answers by the Agenter page switch alone, with no redirect", () =>
    answersByTheSwitch(OTHER_PAGES, agents));
});

describe.each([
  ["the Agenter page open", true],
  ["the Agenter page closed", false],
])(
  "with the agent picture on, without the agent connection, and %s",
  (_name, agents) => {
    beforeEach(() => {
      company(agents, true);
      mocks.extensions.delete("mcp-server");
    });

    it("/skills and a knowledge item lead to Bokföringsregler, where /wiki would send them on, in one step", async () => {
      expect(await leadsTo("/skills")).toBe("/rules");
      expect(await leadsTo("/skills/kunskap.horizontal.swedish-vat")).toBe(
        "/rules",
      );
    });

    it("an own item's pages still open, and every other id answers by the Agenter page switch alone", async () => {
      for (const id of OWN_ITEM_PAGES) await opensItself(id);
      await answersByTheSwitch(OTHER_PAGES, agents);
    });
  },
);

// Accounted ran these for the switch unset and for one naming another company; both are one answer of the API.
describe("with the agent picture off: as before", () => {
  it("/skills is the Agenter page where it is open, with every kind", async () => {
    company(true);
    expect(await open("/skills")).toBe("list");
    // No knowledge-only form: the page is the whole catalogue.
    expect(mocks.list).toHaveBeenLastCalledWith({});
  });

  it("/skills is not found where the Agenter page is closed", async () => {
    company(false);
    expect(await open("/skills")).toBe("not found");
  });

  it("an item, a knowledge item among them, opens its own page where the Agenter page is open", async () => {
    company(true);
    for (const id of [
      "kunskap.horizontal.swedish-vat",
      "bookkeep",
      "community.some-item",
      ...OWN_ITEM_PAGES,
    ]) {
      await opensItself(id);
    }
  });

  it("an item is not found where the Agenter page is closed, an own item's pages among them", async () => {
    company(false);
    await answersByTheSwitch(
      ["kunskap.horizontal.swedish-vat", ...OTHER_PAGES, ...OWN_ITEM_PAGES],
      false,
    );
  });
});

describe("/skills/granskning", () => {
  const answer = (status: number, body: unknown) =>
    mocks.apiFetch.mockImplementation(async () =>
      Response.json(body, { status }),
    );
  // The Agenter page's switch is not the reviewers': the page answers with it off.
  beforeEach(() => company(false));

  it("is the queue for a reviewer with MFA in the session", async () => {
    answer(200, { data: { submissions: [], pending: [], withdrawn: [] } });
    expect(await open("/skills/granskning")).toBe("queue");
    expect(mocks.apiFetch.mock.calls[0][0]).toBe("/community/submissions");
    expect(mocks.queue).toHaveBeenLastCalledWith({ mfaRequired: false });
  });

  it("says how to turn MFA on for a reviewer without it", async () => {
    answer(403, { error: { code: "REVIEWER_MFA_REQUIRED" } });
    expect(await open("/skills/granskning")).toBe("queue");
    expect(mocks.queue).toHaveBeenLastCalledWith({ mfaRequired: true });
  });

  it("is not found for everyone else", async () => {
    answer(404, { error: { code: "NOT_FOUND" } });
    expect(await open("/skills/granskning")).toBe("not found");
  });

  it.each([
    [403, { error: { code: "FORBIDDEN" } }],
    [500, {}],
  ])("shows no queue on any other answer (%i)", async (status, body) => {
    answer(status, body);
    expect(await open("/skills/granskning")).toBe("failed");
    expect(mocks.queue).not.toHaveBeenCalled();
  });
});
