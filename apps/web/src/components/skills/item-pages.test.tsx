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
  CommunityMeta,
  KnowledgeMeta,
  KnowledgeOption,
  ReviewSubmission,
  SkillSummary,
} from "@/lib/agent-skills/types";
import sv from "@/messages/sv.json";
import { ConnectGate } from "./ConnectGate";
import { ConnectHero } from "./ConnectHero";
import { InstructionDetail } from "./InstructionDetail";
import { KindsIntro } from "./KindsIntro";
import { ReviewQueue } from "./ReviewQueue";

/**
 * Fortknox-only cases (Accounted rendered only the empty Skriv själv, create-item.test.ts): the item pages read and save
 * over the API, and hand work to the company's AI from the click. Plus Accounted's knowledge-text-front-matter.test.ts.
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
const NEW_ID = "0d6f6f0e-0000-4000-8000-000000000002";
const COMPLIANCE = "horizontal/swedish-accounting-compliance";
const VAT = "horizontal/swedish-vat";
const PACK_TEXT =
  "---\nname: swedish-vat\n---\n\n# Momsregler\n\nTextens kropp.\n";

const meta = (id: string): KnowledgeMeta => ({
  id,
  tier: id.split("/")[0],
  source: "default",
  title: id,
  summary: "",
  version: 1,
  reviewed_at: null,
});
const option = (id: string): KnowledgeOption => ({
  id,
  tier: id.split("/")[0] as KnowledgeOption["tier"],
  title: id,
  summary: `Om ${id}`,
  version: 1,
  reviewed_at: null,
});
const overview = (bookkeepKnows: string[] = []): AgentsOverview => ({
  agents: [
    {
      id: "bookkeep",
      workflow: { slug: "bookkeep", version: 3 },
      facts_known: 0,
      knowledge: bookkeepKnows.map(meta),
      references: [],
      company: [],
      industry_sections: [],
      connections: [],
      removed: [],
    },
  ],
  facts: 0,
  agreements: 0,
  remembered: 0,
  documents: 0,
  own_knowledge: {},
  own_default: [],
});
const item = (over: Partial<SkillSummary>): SkillSummary => ({
  slug: `own/${OWN_ID}`,
  name: "Representation",
  summary: "Så bokför vi",
  tags: [],
  tier: "own",
  source: "own",
  itemKind: "rules",
  active: true,
  installations: [{ installation_id: OWN_ID, scope: "company" }],
  ...over,
});
const shared = (
  slug: string,
  name: string,
  community: Partial<CommunityMeta> = {},
) =>
  item({
    slug: `community/${slug}`,
    name,
    tier: "community",
    source: "community",
    itemKind: undefined,
    installations: [],
    community: {
      kind: "workflow",
      author: "ekonomen",
      author_shared: 2,
      author_verified: false,
      votes: 4,
      voted: false,
      reviewed_at: null,
      used_by: null,
      industries: [],
      ...community,
    },
  });
const ANALYSIS = item({
  slug: "analys-kassaprognos",
  name: "Cash forecast",
  tier: "workflow",
  source: "accounted",
  itemKind: "analysis",
  installations: [],
});

const json = (data: unknown, status = 200) =>
  new Response(JSON.stringify(data), { status });

let api: Record<string, () => Response | Promise<Response>>;
const requests = (method: string) =>
  mocks.apiFetch.mock.calls
    .filter(([, init]) => (init?.method ?? "GET") === method)
    .map(([path, init]) => ({
      path,
      body: init?.body ? JSON.parse(init.body) : undefined,
    }));

beforeEach(() => {
  sessionStorage.clear();
  localStorage.clear();
  mocks.startInAi.mockReset().mockResolvedValue("prefilled");
  mocks.openAiConnector.mockReset();
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: { writeText: vi.fn().mockResolvedValue(undefined) },
  });
  api = {
    "GET /ai/connections": () =>
      json({ data: ["claude"], agentConnected: true }),
    "GET /skills": () => json({ data: [item({}), ANALYSIS] }),
    "GET /agents": () => json({ data: overview() }),
    "GET /agents/knowledge": () =>
      json({ data: [option(COMPLIANCE), option(VAT)] }),
    "GET /worklist/counts": () => json({ data: { counts: {} } }),
    "GET /skills/usage": () => json({ data: {} }),
    "GET /skills?slug": () => json({ data: { body: PACK_TEXT } }),
  };
  mocks.apiFetch.mockReset().mockImplementation(async (path, init) => {
    const [base, query] = path.split("?");
    const key = `${init?.method ?? "GET"} ${base}${query?.startsWith("slug=") ? "?slug" : ""}`;
    const answer = api[key];
    if (!answer) throw new Error(`no answer for ${key}`);
    return answer();
  });
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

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
const open = (segment: string, at?: string, role?: string) =>
  mount(<InstructionDetail segment={segment} />, { at, role });
const button = (name: string) => screen.findByRole("button", { name });
const press = async (name: string) => fireEvent.click(await button(name));
const fill = (label: string, value: string) =>
  fireEvent.change(screen.getByLabelText(label), { target: { value } });
const here = (history: ReturnType<typeof mount>) =>
  history.location.pathname + history.location.search;

describe("a knowledge pack's page", () => {
  const PACK = "kunskap.horizontal.swedish-vat";

  it("gives the pack to a flow, and takes it back", async () => {
    let knows: string[] = [];
    api["GET /agents"] = () => json({ data: overview(knows) });
    api["PATCH /agents/knowledge"] = () => {
      knows = knows.length ? [] : [VAT];
      return json({ data: {} });
    };
    open(PACK);
    expect(await screen.findByText(T.used_by_none)).toBeTruthy();
    fireEvent.click(
      (await screen.findAllByRole("button", { name: T.give_to_flow }))[0],
    );
    const flow = T.skills.bookkeep.name;
    await waitFor(() =>
      expect(
        mocks.apiFetch.mock.calls.some(([p]) => p === "/agents?client=claude"),
      ).toBe(true),
    );
    await press(T.give_to_named.replace("{name}", flow));
    await press(T.knowledge_remove.replace("{name}", flow));
    await button(T.give_to_named.replace("{name}", flow));
    expect(requests("PATCH").map((r) => r.body)).toEqual([
      { action: "add", agent_id: "bookkeep", atom_id: VAT },
      { action: "remove", agent_id: "bookkeep", atom_id: VAT },
    ]);
  });

  it("tells a pack list that could not be read from a pack that is gone", async () => {
    api["GET /agents/knowledge"] = () => json({}, 500);
    open(PACK);
    expect(await screen.findByText(T.load_failed)).toBeTruthy();
    expect(screen.queryByText(T.not_found)).toBeNull();
    cleanup();
    api["GET /agents/knowledge"] = () => json({ data: [] });
    open(PACK);
    expect(await screen.findByText(T.not_found)).toBeTruthy();
  });

  it("lets a viewer read, and not give", async () => {
    open(PACK, undefined, "viewer");
    expect(await screen.findByText(T.viewer_note_item)).toBeTruthy();
    const give = screen.getAllByRole("button", { name: T.give_to_flow });
    expect(give).toHaveLength(1);
    expect((give[0] as HTMLButtonElement).disabled).toBe(true);
  });
});

/** Accounted's knowledge-text-front-matter.test.ts, on the rendered page instead of the source text. */
describe("a knowledge item's text is shown without its front matter", () => {
  it.todo(
    "renders the text from after the front matter in the knowledge item view (KnowledgeItemView, agent.web.08)",
  );
  it.todo(
    "is the one view both the panel and the item's own page show (KnowledgeItemView, agent.web.08)",
  );

  it("copies the whole text, front matter included", async () => {
    open("kunskap.horizontal.swedish-vat");
    const copy = await button(T.copy_contents);
    await waitFor(() =>
      expect((copy as HTMLButtonElement).disabled).toBe(false),
    );
    fireEvent.click(copy);
    expect(navigator.clipboard.writeText).toHaveBeenCalledWith(PACK_TEXT);
  });

  it("renders the same text the same way on the catalogue's item page", async () => {
    open("kunskap.horizontal.swedish-vat");
    await press(T.show_ai_text);
    expect(
      await screen.findByRole("heading", { name: "Momsregler" }),
    ).toBeTruthy();
    expect(document.getElementById("item-body")?.textContent).not.toContain(
      "name: swedish-vat",
    );
  });

  it("still hands an own item's whole text to the editor", async () => {
    api["GET /skills?slug"] = () =>
      json({ data: { body: "---\nname: x\n---\n\nVår text\n" } });
    open(`egen.${OWN_ID}`);
    const edit = await button(T.edit);
    await waitFor(() =>
      expect((edit as HTMLButtonElement).disabled).toBe(false),
    );
    fireEvent.click(edit);
    const text = await screen.findByLabelText<HTMLTextAreaElement>(
      T.field_contents,
    );
    expect(text.value).toContain("name: x");
  });
});

describe("an own item's page", () => {
  it("saves an edit over the same item and shows it again", async () => {
    api["GET /skills?slug"] = () =>
      json({
        data: { body: "# Representation\n\nSå bokför vi\n\nHögst 300 kr.\n" },
      });
    api[`PATCH /skills/${OWN_ID}`] = () => json({ data: {} });
    open(`egen.${OWN_ID}`);
    await screen.findByText("Högst 300 kr.");
    await press(T.edit);
    await screen.findByLabelText(T.field_contents);
    fill(T.field_contents, "Högst 400 kr.");
    await press(T.edit_save);
    await button(T.edit);
    expect(requests("PATCH")).toEqual([
      {
        path: `/skills/${OWN_ID}`,
        body: {
          action: "edit",
          name: "Representation",
          description: "Så bokför vi",
          body: "# Representation\n\nSå bokför vi\n\nHögst 400 kr.\n",
        },
      },
    ]);
  });

  it("says so when the item changed or was shared meanwhile", async () => {
    api[`PATCH /skills/${OWN_ID}`] = () =>
      json({ error: { code: "CONFLICT" } }, 409);
    open(`egen.${OWN_ID}`);
    await screen.findByText("Textens kropp.");
    await press(T.edit);
    await screen.findByLabelText(T.field_contents);
    await press(T.edit_save);
    expect((await screen.findByRole("alert")).textContent).toBe(
      T.edit_conflict,
    );
  });

  it("is frozen while it is shared", async () => {
    api["GET /skills"] = () =>
      json({ data: [item({ shareStatus: "submitted" })] });
    open(`egen.${OWN_ID}`);
    expect(await screen.findByText(T.edit_frozen)).toBeTruthy();
    expect(screen.queryByRole("button", { name: T.edit })).toBeNull();
    expect(screen.queryByText(T.delete_title_rules)).toBeNull();
  });

  it("is deleted, back to the company's own list", async () => {
    api[`DELETE /skills/${OWN_ID}`] = () => {
      api["GET /skills"] = () => json({ data: [] });
      return json({ data: {} });
    };
    const history = open(`egen.${OWN_ID}`);
    await press(T.delete);
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: T.delete }));
    await waitFor(() =>
      expect(here(history)).toBe("/skills?typ=kunskap&vy=egna"),
    );
  });
});

describe("an analysis' page", () => {
  it("starts in the company's AI as fixed text, the company pinned apart", async () => {
    open("analys.analys-kassaprognos");
    await press(T.start_in_web);
    const [client, target, prompt, fixedText] = mocks.startInAi.mock.calls[0];
    expect([client, target, fixedText]).toEqual(["claude", "web", true]);
    expect(prompt.bare).toContain("skill:analys-kassaprognos");
    expect(prompt.bare).not.toContain("Acme AB");
    expect(prompt.pinned).toContain("Acme AB");
  });

  it("connects an AI first when none is connected, and offers no routine", async () => {
    api["GET /ai/connections"] = () =>
      json({ data: [], agentConnected: false });
    open("analys.analys-kassaprognos");
    await press(T.connect_client.replace("{client}", "Claude"));
    expect(mocks.openAiConnector).toHaveBeenCalledOnce();
    expect(mocks.startInAi).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: T.routine_open })).toBeNull();
  });

  it("is scheduled in Claude from the click: copied, and Claude opened in a new tab", async () => {
    const tab = { opener: {}, location: { replace: vi.fn() } };
    vi.spyOn(window, "open").mockReturnValue(tab as unknown as Window);
    // An analysis only reads, so a viewer may schedule one.
    open("analys.analys-kassaprognos", undefined, "viewer");
    await press(T.routine_open);
    fireEvent.change(screen.getByLabelText(T.routine_how_often), {
      target: { value: "daily" },
    });
    expect(screen.queryByLabelText(T.routine_day)).toBeNull();
    await press(T.routine_go);
    expect(
      (await screen.findByText(new RegExp(T.routine_sent_web))).textContent,
    ).toContain(T.routine_after);
    expect(tab.opener).toBeNull();
    expect(tab.location.replace).toHaveBeenCalledWith(
      "https://claude.ai/cowork/new",
    );
    const copied = vi.mocked(navigator.clipboard.writeText).mock.calls[0][0];
    expect(copied).toContain("skill:analys-kassaprognos");
    expect(copied).toContain("Acme AB");
  });

  it("says so when the browser blocked the new tab", async () => {
    vi.spyOn(window, "open").mockReturnValue(null);
    // The hand-over from Skriv själv opens the panel filled in.
    open(
      "analys.analys-kassaprognos",
      "/skills/x?rutin=weekly&dag=fri&tid=08:15",
    );
    await button(T.routine_go);
    expect(screen.getByLabelText<HTMLSelectElement>(T.routine_day).value).toBe(
      "fri",
    );
    expect(screen.getByLabelText<HTMLInputElement>(T.routine_time).value).toBe(
      "08:15",
    );
    await press(T.routine_go);
    expect(
      await screen.findByRole("link", { name: T.routine_open_claude }),
    ).toBeTruthy();
  });
});

describe("the community's items", () => {
  it("shows a vote at once, and takes it back when it did not save", async () => {
    api["GET /skills"] = () => json({ data: [shared("moms", "Momsen")] });
    let answer = (_: Response) => {};
    api["POST /agents/community/feedback"] = () =>
      new Promise((resolve) => {
        answer = resolve;
      });
    open("community.moms");
    fireEvent.click(
      await screen.findByRole("button", { name: new RegExp(T.vote) }),
    );
    expect(
      (await screen.findByRole("button", { name: new RegExp(T.voted) }))
        .textContent,
    ).toContain("5");
    expect(requests("POST")).toEqual([
      {
        path: "/agents/community/feedback",
        body: { slug: "community/moms", vote: true },
      },
    ]);
    answer(json({}, 500));
    expect(
      (await screen.findByRole("button", { name: new RegExp(T.vote) }))
        .textContent,
    ).toContain("4");
  });

  it("lists what one author shared, most upvoted first", async () => {
    api["GET /skills"] = () =>
      json({
        data: [
          item({}),
          shared("a", "Lägst", { votes: 1 }),
          shared("b", "Någon annans", { author: "annan", votes: 50 }),
          shared("c", "Högst", { votes: 9, author_verified: true }),
        ],
      });
    open("av.ekonomen");
    expect(await screen.findByText(T.author_verified)).toBeTruthy();
    const links = screen
      .getAllByRole("link")
      .map((a) => a.getAttribute("href"));
    expect(links.filter((h) => h?.includes("community."))).toEqual([
      "/skills/community.c",
      "/skills/community.a",
    ]);
    expect(
      screen.getByText(T.creator_votes).nextElementSibling?.textContent,
    ).toBe("10");
  });

  it("says when nobody shared under that name", async () => {
    open("av.ingen");
    expect(await screen.findByText(T.creator_not_found)).toBeTruthy();
  });
});

describe("Skriv själv", () => {
  async function write() {
    await screen.findByLabelText(T.field_name);
    fill(T.field_name, "Påminn");
    fill(T.write_description, "Efter 14 dagar");
    fireEvent.paste(screen.getByPlaceholderText(T.create_step_first), {
      clipboardData: { getData: () => "1. Hämta\n- Påminn\n\n" },
    });
  }

  beforeEach(() => {
    api["POST /skills"] = () => json({ data: { id: NEW_ID } });
  });

  it("saves a pasted list as numbered steps and opens the new flow", async () => {
    const history = open("ny");
    await write();
    await press(T.write_save);
    await waitFor(() => expect(here(history)).toBe(`/skills/own-${NEW_ID}`));
    expect(requests("POST")).toEqual([
      {
        path: "/skills",
        body: {
          kind: "own",
          item_kind: "workflow",
          name: "Påminn",
          description: "Efter 14 dagar",
          body: "# Påminn\n\nEfter 14 dagar\n\n## Steg\n\n1. Hämta\n2. Påminn\n",
        },
      },
    ]);
    expect(requests("PATCH")).toEqual([]);
    expect(sessionStorage.length).toBe(0);
  });

  it("opens the new flow on its knowledge, saying so, when the chosen knowledge did not save", async () => {
    api["PATCH /agents/knowledge"] = () => json({}, 500);
    const history = open("ny");
    await write();
    const name = T.knowledge_names["swedish-accounting-compliance"];
    await press(T.knowledge_remove.replace("{name}", name));
    await press(T.write_save);
    await waitFor(() =>
      expect(here(history)).toBe(`/skills/own-${NEW_ID}?kunskap=fel`),
    );
    expect(requests("PATCH")).toEqual([
      {
        path: "/agents/knowledge",
        body: {
          action: "remove",
          agent_id: `own/${NEW_ID}`,
          atom_id: COMPLIANCE,
        },
      },
    ]);
  });

  it("sends a chosen routine to Claude and hands it to the new page", async () => {
    const tab = { opener: {}, location: { replace: vi.fn() } };
    vi.spyOn(window, "open").mockReturnValue(tab as unknown as Window);
    const history = open("ny");
    await write();
    fireEvent.change(await screen.findByLabelText(T.routine_how_often), {
      target: { value: "weekly" },
    });
    await press(T.write_save_schedule);
    await waitFor(() =>
      expect(here(history)).toBe(
        `/skills/own-${NEW_ID}?rutin=weekly&dag=mon&tid=07%3A00&skickad=web`,
      ),
    );
    expect(vi.mocked(navigator.clipboard.writeText).mock.calls[0][0]).toContain(
      `agent:own/${NEW_ID}`,
    );
  });

  it("keeps what was typed for the tab, and what could not be saved on the page", async () => {
    api["POST /skills"] = () =>
      json({ error: { code: "VALIDATION_ERROR" } }, 400);
    open("ny");
    await write();
    await press(T.write_save);
    expect((await screen.findByRole("alert")).textContent).toBe(
      T.write_invalid.replaceAll("'", ""),
    );
    cleanup();
    open("ny");
    await waitFor(() =>
      expect(screen.getByLabelText<HTMLInputElement>(T.field_name).value).toBe(
        "Påminn",
      ),
    );
    expect(screen.getByDisplayValue("Hämta")).toBeTruthy();
  });
});

describe("the review queue", () => {
  const submission: ReviewSubmission = {
    id: "s1",
    title: "Delad",
    description: "",
    kind: "workflow",
    author: "ekonomen",
    submitted_at: null,
    slug: "delad",
    skill_md: "# Delad",
    github_url: "https://github.com/new",
    privacy: [{ kind: "email", sample: "a@b.se" }],
  };
  const pending = {
    slug: "sammanslagen",
    title: "Sammanslagen",
    description: "",
    kind: "rules" as const,
    author: "",
    body: "# S",
    sha: "abc",
    source: "https://github.com/s",
    privacy: [],
  };
  beforeEach(() => {
    api["GET /community/submissions"] = () =>
      json({
        data: { submissions: [submission], pending: [pending], withdrawn: [] },
      });
  });

  it("asks nothing of the API without MFA", async () => {
    mount(<ReviewQueue mfaRequired />);
    expect(await screen.findByText(T.review_mfa_required)).toBeTruthy();
    expect(mocks.apiFetch).not.toHaveBeenCalled();
  });

  it("approves the exact text when it is opened as a pull request", async () => {
    api["POST /community/submissions/s1/approve"] = () => json({});
    mount(<ReviewQueue />);
    expect((await screen.findByRole("alert")).textContent).toContain(
      "e-post: a@b.se",
    );
    fireEvent.click(screen.getByRole("link", { name: T.review_open_pr }));
    expect(requests("POST").map((r) => r.path)).toEqual([
      "/community/submissions/s1/approve",
    ]);
  });

  it("sends a submission back with a reason, and reads the list again", async () => {
    api["POST /community/submissions/s1/send-back"] = () => {
      api["GET /community/submissions"] = () =>
        json({ data: { submissions: [], pending: [], withdrawn: [] } });
      return json({});
    };
    mount(<ReviewQueue />);
    await press(T.review_send_back);
    const confirm = await button(T.review_send_back_confirm);
    expect((confirm as HTMLButtonElement).disabled).toBe(true);
    fill(T.review_reason, " Innehåller kundnamn ");
    fireEvent.click(confirm);
    expect(await screen.findByText(T.review_empty)).toBeTruthy();
    expect(requests("POST")[0].body).toEqual({ reason: "Innehåller kundnamn" });
  });

  it("does not publish a text that changed since it was read", async () => {
    api["POST /community/items/sammanslagen/approve"] = () => json({}, 409);
    mount(<ReviewQueue />);
    await press(T.review_approve);
    expect(await screen.findByText(T.review_changed)).toBeTruthy();
    expect(requests("POST")[0].body).toEqual({ sha: "abc" });
  });
});

describe("before an AI is connected", () => {
  it("connects the chosen AI from the hero and from the gate", async () => {
    const onConnect = vi.fn();
    mount(<ConnectHero onConnect={onConnect} />);
    await press("ChatGPT");
    cleanup();
    mount(<ConnectGate open onClose={() => {}} onConnect={onConnect} />);
    await press(T.connect_client.replace("{client}", "Grok"));
    expect(onConnect.mock.calls).toEqual([["chatgpt"], ["grok"]]);
  });
});

describe("the first visit's explanation", () => {
  it("opens once per company", async () => {
    mount(<KindsIntro companyId="c1" />);
    await press(T.intro_close);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    cleanup();
    mount(
      <>
        <KindsIntro companyId="c1" />
        <p>page</p>
      </>,
    );
    await screen.findByText("page");
    expect(screen.queryByRole("dialog")).toBeNull();
    cleanup();
    mount(<KindsIntro companyId="c2" />);
    expect(await screen.findByText(T.intro_label)).toBeTruthy();
  });
});
