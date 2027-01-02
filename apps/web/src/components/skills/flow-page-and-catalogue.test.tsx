// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  createMemoryHistory,
  createRootRoute,
  createRouter,
  RouterProvider,
} from "@tanstack/react-router";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import type { ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  type CompanyContextValue,
  CompanyProvider,
} from "@/contexts/CompanyContext";
import type {
  AgentsOverview,
  KnowledgeMeta,
  KnowledgeOption,
  SkillSummary,
} from "@/lib/agent-skills/types";
import sv from "@/messages/sv.json";
import { AgentDetail } from "./AgentDetail";
import { Catalog, CatalogCreateMenu } from "./Catalog";

/**
 * Fortknox-only cases (Accounted tested neither file): a flow's page reads and changes what the flow carries over the
 * API, and the catalogue lists, filters and links the items of each kind.
 */
const mocks = vi.hoisted(() => ({
  apiFetch: vi.fn(),
  startInAi: vi.fn(),
  openAiConnector: vi.fn(),
}));
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch: mocks.apiFetch }));
vi.mock("@/lib/reference-data/hooks", () => ({
  useCashAccounts: () => ({ cashAccounts: [] }),
}));
vi.mock("./run", async (original) => ({
  ...(await original<typeof import("./run")>()),
  startInAi: mocks.startInAi,
}));
vi.mock("@/lib/onboarding/ai-clients", async (original) => ({
  ...(await original<typeof import("@/lib/onboarding/ai-clients")>()),
  openAiConnector: mocks.openAiConnector,
}));

const T = sv.skills_registry;
const OWN_ID = "0d6f6f0e-0000-4000-8000-000000000001";

const meta = (id: string, source: "default" | "added"): KnowledgeMeta => ({
  id,
  tier: id.split("/")[0],
  source,
  title: id,
  summary: "",
  version: 1,
  reviewed_at: null,
});
const option = (
  id: string,
  tier: KnowledgeOption["tier"],
): KnowledgeOption => ({
  id,
  tier,
  title: id,
  summary: `Om ${id}`,
  version: 1,
  reviewed_at: null,
});

const COMPLIANCE = "horizontal/swedish-accounting-compliance";
const VAT = "horizontal/swedish-vat";
const PAYROLL = "horizontal/swedish-payroll";
const OPTIONS = [
  option(COMPLIANCE, "horizontal"),
  option(VAT, "horizontal"),
  option(PAYROLL, "horizontal"),
  option("vertical/e-handel", "vertical"),
];

function overview(): AgentsOverview {
  return {
    agents: [
      {
        id: "bookkeep",
        workflow: { slug: "bookkeep", version: 3 },
        facts_known: 2,
        knowledge: [meta(COMPLIANCE, "default"), meta(VAT, "default")],
        references: [],
        company: [],
        industry_sections: [],
        connections: [
          { kind: "bank", status: "missing", settings_href: "/settings/bank" },
          { kind: "mail", status: "in_ai" },
        ],
        removed: [],
      },
    ],
    facts: 0,
    agreements: 0,
    remembered: 0,
    documents: 0,
    own_knowledge: {},
    own_default: [meta(COMPLIANCE, "default")],
  };
}

function ownFlow(over: Partial<SkillSummary> = {}): SkillSummary {
  return {
    slug: `own/${OWN_ID}`,
    name: "Fredagsrutin",
    summary: "Går igenom veckan",
    tags: [],
    tier: "own",
    source: "own",
    itemKind: "workflow",
    active: true,
    installations: [{ installation_id: OWN_ID, scope: "company" }],
    ...over,
  };
}

const disabled = (button: HTMLElement) =>
  (button as HTMLButtonElement).disabled;

const json = (data: unknown, status = 200) =>
  new Response(JSON.stringify(data), { status });

/** The API's answers by path; a case replaces the ones it is about. */
let api: Record<string, () => Response | Promise<Response>>;
const requests = (method: string) =>
  mocks.apiFetch.mock.calls
    .filter(([, init]) => (init?.method ?? "GET") === method)
    .map(([path, init]) => ({
      path,
      body: init?.body ? JSON.parse(init.body) : undefined,
    }));

beforeEach(() => {
  mocks.startInAi.mockReset().mockResolvedValue("prefilled");
  mocks.openAiConnector.mockReset();
  api = {
    "GET /ai/connections": () =>
      json({ data: ["claude"], agentConnected: true }),
    "GET /skills": () => json({ data: [ownFlow()] }),
    "GET /agents": () => json({ data: overview() }),
    "GET /agents/knowledge": () => json({ data: OPTIONS }),
    "GET /worklist/counts": () => json({ data: { counts: {} } }),
    "GET /skills/usage": () => json({ data: {} }),
    "GET /skills?slug": () =>
      json({ data: { body: "# X\n\n1. Hämta veckan\n2. Bokför den\n" } }),
  };
  mocks.apiFetch.mockReset().mockImplementation(async (path, init) => {
    const [base, query] = path.split("?");
    const key = `${init?.method ?? "GET"} ${base}${query?.startsWith("slug=") ? "?slug" : ""}`;
    const answer = api[key];
    if (!answer) throw new Error(`no answer for ${key}`);
    return answer();
  });
});
afterEach(cleanup);

function mount(
  node: ReactNode,
  { at = "/skills", role = "owner" }: { at?: string; role?: string } = {},
) {
  const company = {
    company: { id: "c1", name: "Acme AB", entity_type: "aktiebolag" },
    role,
    companies: [],
    capabilities: [],
  } as unknown as CompanyContextValue;
  const history = createMemoryHistory({ initialEntries: [at] });
  const router = createRouter({
    history,
    routeTree: createRootRoute({
      component: () => (
        <QueryClientProvider
          client={
            new QueryClient({ defaultOptions: { queries: { retry: false } } })
          }
        >
          <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
            <CompanyProvider value={company}>{node}</CompanyProvider>
          </IntlProvider>
        </QueryClientProvider>
      ),
      notFoundComponent: () => null,
    }),
  });
  render(<RouterProvider router={router} />);
  return history;
}

const openKnowledge = async () =>
  fireEvent.click(await screen.findByRole("button", { name: T.knowledge_add }));

describe("a flow's page", () => {
  it("shows one of the product's flows: its steps, its connections and its knowledge", async () => {
    mount(<AgentDetail segment="bookkeep" />);
    expect(await screen.findByText(T.skills.bookkeep.steps[0])).toBeTruthy();
    const bank = await screen.findByRole("link", {
      name: new RegExp(T.conn_bank),
    });
    expect(bank.getAttribute("href")).toBe("/settings/bank");
    expect(
      screen
        .getByRole("link", { name: T.knowledge_names["swedish-vat"] })
        .getAttribute("href"),
    ).toBe("/skills/kunskap.horizontal.swedish-vat");
    expect(screen.getByText(/2 av 7/)).toBeTruthy();
  });

  it("starts the flow in Claude with the company pinned apart from the prompt", async () => {
    mount(<AgentDetail segment="bookkeep" />);
    fireEvent.click(
      await screen.findByRole("button", { name: T.start_in_web }),
    );
    const [client, target, prompt, fixedText] = mocks.startInAi.mock.calls[0];
    expect([client, target, fixedText]).toEqual(["claude", "web", true]);
    expect(prompt.bare).toContain("bookkeep");
    expect(prompt.bare).not.toContain("Acme AB");
    expect(prompt.pinned).toContain("Acme AB");
  });

  it("offers to connect Claude when no AI is connected", async () => {
    api["GET /ai/connections"] = () =>
      json({ data: [], agentConnected: false });
    mount(<AgentDetail segment="bookkeep" />);
    fireEvent.click(
      await screen.findByRole("button", {
        name: T.connect_client.replace("{client}", "Claude"),
      }),
    );
    expect(mocks.openAiConnector).toHaveBeenCalledOnce();
    expect(mocks.startInAi).not.toHaveBeenCalled();
  });

  it("keeps the start button when the connection could not be read", async () => {
    api["GET /ai/connections"] = () => json({}, 500);
    mount(<AgentDetail segment="bookkeep" />);
    expect(
      await screen.findByRole("button", { name: T.start_in_web }),
    ).toBeTruthy();
  });

  it("adds knowledge at once and saves it", async () => {
    let save = (_: Response) => {};
    api["PATCH /agents/knowledge"] = () =>
      new Promise((resolve) => {
        save = resolve;
      });
    mount(<AgentDetail segment="bookkeep" />);
    await openKnowledge();
    const name = T.knowledge_names["swedish-payroll"];
    const card = (await screen.findByText(name)).closest("div")!;
    fireEvent.click(
      within(card).getByRole("button", { name: T.knowledge_add }),
    );
    const removes = T.knowledge_remove.replace("{name}", name);
    // Held before the server has answered.
    expect(
      await within(card).findByRole("button", { name: removes }),
    ).toBeTruthy();
    expect(requests("PATCH")).toEqual([
      {
        path: "/agents/knowledge",
        body: { action: "add", agent_id: "bookkeep", atom_id: PAYROLL },
      },
    ]);
    const saved = overview();
    saved.agents[0].knowledge.push(meta(PAYROLL, "added"));
    saved.agents[0].facts_known = 3;
    api["GET /agents"] = () => json({ data: saved });
    save(json({ data: {} }));
    fireEvent.click(
      screen.getByRole("button", { name: T.knowledge_picker_done }),
    );
    expect(await screen.findByText("+1")).toBeTruthy();
    // The server's own answer replaces the guess.
    expect(await screen.findByText(/3 av 7/)).toBeTruthy();
  });

  it("puts the list back and says so when the change did not save", async () => {
    api["PATCH /agents/knowledge"] = () => json({}, 500);
    mount(<AgentDetail segment="bookkeep" />);
    await openKnowledge();
    // The list comes back from what was shown, not from a new read.
    api["GET /agents"] = () => new Promise(() => {});
    const name = T.knowledge_names["swedish-payroll"];
    const card = (await screen.findByText(name)).closest("div")!;
    fireEvent.click(
      within(card).getByRole("button", { name: T.knowledge_add }),
    );
    expect((await screen.findByRole("alert")).textContent).toBe(
      T.knowledge_save_failed,
    );
    expect(
      within(card).getByRole("button", { name: T.knowledge_add }),
    ).toBeTruthy();
  });

  it("opens the knowledge, saying so, when what Skriv själv chose did not save", async () => {
    mount(<AgentDetail segment="bookkeep" />, {
      at: "/skills/bookkeep?kunskap=fel",
    });
    expect((await screen.findByRole("alert")).textContent).toBe(
      T.knowledge_save_failed,
    );
  });

  it("reads an own flow's steps from its text and lets its company change and delete it", async () => {
    api[`DELETE /skills/${OWN_ID}`] = () => json({ data: {} });
    const history = mount(<AgentDetail segment={`own-${OWN_ID}`} />);
    expect(await screen.findByText("Hämta veckan")).toBeTruthy();
    expect(screen.getByText("Bokför den")).toBeTruthy();
    expect(disabled(screen.getByRole("button", { name: T.edit }))).toBe(false);
    fireEvent.click(
      screen.getByRole("button", { name: new RegExp(T.section_advanced) }),
    );
    fireEvent.click(await screen.findByRole("button", { name: T.delete }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: T.delete }));
    await waitFor(() => expect(history.location.pathname).toBe("/skills"));
    expect(requests("DELETE")).toEqual([
      { path: `/skills/${OWN_ID}`, body: undefined },
    ]);
  });

  it("shares an own flow under a handle, never under the product's own name", async () => {
    api[`PATCH /skills/${OWN_ID}`] = () => json({ data: {} });
    mount(<AgentDetail segment={`own-${OWN_ID}`} />);
    fireEvent.click(
      await screen.findByRole("button", {
        name: new RegExp(T.section_advanced),
      }),
    );
    fireEvent.click(await screen.findByRole("button", { name: T.adv_share }));
    const handle = await screen.findByRole("textbox");
    fireEvent.click(screen.getByLabelText(T.share_confirm));
    const submit = screen.getByRole("button", { name: T.share_submit });
    fireEvent.change(handle, { target: { value: "Fortknox-team" } });
    expect(screen.getByText(T.share_handle_reserved)).toBeTruthy();
    expect(disabled(submit)).toBe(true);
    fireEvent.change(handle, { target: { value: "anna" } });
    fireEvent.click(submit);
    await waitFor(() =>
      expect(requests("PATCH")).toEqual([
        {
          path: `/skills/${OWN_ID}`,
          body: {
            action: "submit",
            confirmed_no_customer_data: true,
            author_handle: "anna",
          },
        },
      ]),
    );
  });

  it("freezes a shared flow: no edit, no delete", async () => {
    api["GET /skills"] = () =>
      json({ data: [ownFlow({ shareStatus: "submitted" })] });
    mount(<AgentDetail segment={`own-${OWN_ID}`} />);
    expect(await screen.findByText(T.edit_frozen)).toBeTruthy();
    expect(screen.queryByRole("button", { name: T.edit })).toBeNull();
    fireEvent.click(
      screen.getByRole("button", { name: new RegExp(T.section_advanced) }),
    );
    expect(
      disabled(await screen.findByRole("button", { name: T.share_withdraw })),
    ).toBe(false);
    expect(screen.queryByRole("button", { name: T.delete })).toBeNull();
  });

  it("does not start a draft; a person adds it first", async () => {
    api["GET /skills"] = () => json({ data: [ownFlow({ draft: true })] });
    api[`PATCH /skills/${OWN_ID}`] = () => json({ data: {} });
    mount(<AgentDetail segment={`own-${OWN_ID}`} />);
    expect(await screen.findByText(T.draft_run_hint)).toBeTruthy();
    expect(screen.queryByRole("button", { name: T.start_in_web })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: T.add_draft_workflow }));
    await waitFor(() =>
      expect(requests("PATCH")[0]?.body).toEqual({ action: "add" }),
    );
  });

  it("tells a viewer why nothing can be changed", async () => {
    mount(<AgentDetail segment={`own-${OWN_ID}`} />, { role: "viewer" });
    expect(await screen.findByText(T.viewer_note_item)).toBeTruthy();
    expect(disabled(await screen.findByRole("button", { name: T.edit }))).toBe(
      true,
    );
    expect(screen.queryByRole("button", { name: T.knowledge_add })).toBeNull();
  });

  it("says an own flow is gone, and apart from that that the list could not be read", async () => {
    api["GET /skills"] = () => json({ data: [] });
    mount(<AgentDetail segment={`own-${OWN_ID}`} />);
    expect(await screen.findByText(T.not_found)).toBeTruthy();
    cleanup();
    api["GET /skills"] = () => json({}, 500);
    mount(<AgentDetail segment={`own-${OWN_ID}`} />);
    expect(await screen.findByText(T.load_failed)).toBeTruthy();
    expect(screen.queryByText(T.not_found)).toBeNull();
  });
});

describe("the catalogue", () => {
  const shared: SkillSummary = {
    ...ownFlow(),
    slug: "community/kassakoll",
    name: "Kassakoll",
    summary: "Stämmer av kassan",
    tier: "community",
    source: "community",
    itemKind: undefined,
    installations: [],
    community: {
      kind: "workflow",
      author: "anna",
      author_shared: 1,
      author_verified: false,
      votes: 4,
      voted: false,
      reviewed_at: null,
      used_by: null,
      industries: ["e-handel"],
    },
  };
  const onCreate = vi.fn();
  function catalogue(over: Partial<Parameters<typeof Catalog>[0]> = {}) {
    return (
      <Catalog
        hrefBase="/skills"
        catalog={[shared, ownFlow()]}
        options={OPTIONS}
        overview={overview()}
        usage={{ bookkeep: { count: 9, last_at: "2026-11-01" } }}
        own={[ownFlow({ draft: true })]}
        companyIndustry={null}
        client="claude"
        aiReady
        canWrite
        onCreate={onCreate}
        gate={null}
        {...over}
      />
    );
  }
  const rows = () =>
    within(screen.getByRole("table"))
      .getAllByRole("link")
      .map((link) => [link.textContent, link.getAttribute("href")]);

  it("opens on the flows: Kvittojakten in the banner, the most used below it", async () => {
    mount(catalogue());
    await screen.findByRole("table");
    expect(
      screen
        .getByRole("link", { name: T.skills.kvittojakten.name })
        .getAttribute("href"),
    ).toBe("/skills/kvittojakten");
    expect(rows()).toEqual([
      [T.skills.bookkeep.name, "/skills/bookkeep"],
      ["Kassakoll", "/skills/community.kassakoll"],
      [T.skills["quarterly-vat-review"].name, "/skills/quarterly-vat-review"],
      [T.skills["month-end-close"].name, "/skills/month-end-close"],
    ]);
    expect(
      screen.getByText(T.status_needs.replace("{conn}", T.conn_bank)),
    ).toBeTruthy();
  });

  it("searches names and descriptions, and says when nothing matches", async () => {
    mount(catalogue());
    const search = await screen.findByLabelText(T.search_label);
    fireEvent.change(search, { target: { value: "KASSAN" } });
    expect(rows()).toEqual([["Kassakoll", "/skills/community.kassakoll"]]);
    fireEvent.change(search, { target: { value: "finns inte" } });
    expect(screen.getByText(T.no_hits)).toBeTruthy();
    fireEvent.click(
      screen.getByRole("button", { name: sv.common.clear_search }),
    );
    expect(rows()).toHaveLength(4);
  });

  it("keeps the kind, the view and the category in the address", async () => {
    const history = mount(catalogue());
    fireEvent.click(
      await screen.findByRole("button", {
        name: new RegExp(T.category_names["e-handel"]),
      }),
    );
    await waitFor(() =>
      expect(history.location.search).toBe("?kategori=vertical.e-handel"),
    );
    expect(rows()).toEqual([["Kassakoll", "/skills/community.kassakoll"]]);
    fireEvent.click(screen.getByText(T.kind_rules));
    await waitFor(() => expect(history.location.search).toBe("?typ=kunskap"));
    fireEvent.click(screen.getByText(T.view_own));
    await waitFor(() =>
      expect(history.location.search).toBe("?typ=kunskap&vy=egna"),
    );
    // What the company's flows carry: two of the three general packs.
    expect(screen.getByText(T.own_rules_carried)).toBeTruthy();
    expect(rows().map(([, href]) => href)).toEqual([
      "/skills/kunskap.horizontal.swedish-accounting-compliance",
      "/skills/kunskap.horizontal.swedish-vat",
    ]);
  });

  it("marks a draft the company's AI saved, and leads to it", async () => {
    mount(catalogue(), { at: "/skills?vy=egna" });
    await screen.findByRole("table");
    expect(rows()).toEqual([["Fredagsrutin", `/skills/own-${OWN_ID}`]]);
    expect(screen.getByText(T.draft_tag)).toBeTruthy();
  });

  it("shows knowledge alone when that is all the page is for", async () => {
    mount(catalogue({ knowledgeOnly: true }), { at: "/skills?vy=egna" });
    await screen.findByRole("table");
    expect(screen.queryByText(T.kind_workflow)).toBeNull();
    expect(screen.queryByText(T.view_own)).toBeNull();
    expect(rows()).toHaveLength(3);
    for (const [, href] of rows()) expect(href).toMatch(/^\/skills\/kunskap\./);
  });

  it("holds the connect step in the banner's place, and on top of a list", async () => {
    mount(catalogue({ gate: <p>Anslut först</p>, pending: <p>Adressen</p> }));
    expect(await screen.findByText("Anslut först")).toBeTruthy();
    expect(screen.queryByText("Adressen")).toBeNull();
    // With no banner, its flow is in the list.
    expect(rows().map(([name]) => name)).toContain(T.skills.kvittojakten.name);
    fireEvent.change(screen.getByLabelText(T.search_label), {
      target: { value: "kassa" },
    });
    expect(screen.getByText("Adressen")).toBeTruthy();
  });

  it("starts the banner's flow, and only once an AI is connected", async () => {
    mount(catalogue());
    fireEvent.click(
      await screen.findByRole("button", { name: T.start_in_web }),
    );
    expect(mocks.startInAi.mock.calls[0][2].bare).toContain("kvittojakten");
    cleanup();
    mount(catalogue({ aiReady: false }));
    await screen.findByRole("table");
    expect(screen.queryByRole("button", { name: T.start_in_web })).toBeNull();
  });

  it("creates on the kind in view, with the AI or by hand", async () => {
    const history = mount(
      <CatalogCreateMenu
        hrefBase="/skills"
        client="claude"
        canWrite
        onCreate={onCreate}
      />,
      { at: "/skills?typ=analyser" },
    );
    const open = async () =>
      fireEvent.keyDown(
        await screen.findByRole("button", { name: T.create_button }),
        { key: "Enter" },
      );
    await open();
    fireEvent.click(
      await screen.findByRole("menuitem", {
        name: T.create_with.replace("{client}", "Claude"),
      }),
    );
    expect(onCreate).toHaveBeenCalledWith("analysis");
    await open();
    fireEvent.click(
      await screen.findByRole("menuitem", { name: T.create_manual }),
    );
    await waitFor(() =>
      expect(history.location.href).toBe("/skills/ny?typ=analyser"),
    );
  });
});
