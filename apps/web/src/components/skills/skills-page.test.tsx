// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  createMemoryHistory,
  createRootRoute,
  createRouter,
  RouterProvider,
} from "@tanstack/react-router";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  type CompanyContextValue,
  CompanyProvider,
} from "@/contexts/CompanyContext";
import type { AgentsOverview, SkillSummary } from "@/lib/agent-skills/types";
import type { AiClient } from "@/lib/onboarding/ai-clients";
import sv from "@/messages/sv.json";
import { SkillsPage } from "./SkillsPage";

/** Fortknox-only cases (Accounted has none for this page): the connection it owns, and what it hands to the catalogue. */
const mocks = vi.hoisted(() => ({
  apiFetch: vi.fn(),
  openAiConnector: vi.fn(),
  writeText: vi.fn(),
}));
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch: mocks.apiFetch }));
vi.mock("@/lib/onboarding/ai-clients", async (original) => ({
  ...(await original<typeof import("@/lib/onboarding/ai-clients")>()),
  openAiConnector: mocks.openAiConnector,
}));

const T = sv.skills_registry;
const INTRO_SEEN = "erp_agentinstruktioner_intro_seen:c1";
const OWN: SkillSummary = {
  slug: "own/0d6f6f0e-0000-4000-8000-000000000001",
  name: "Fredagsrutin",
  summary: "Det vi gör på fredagar",
  tags: [],
  tier: "own",
  source: "own",
  itemKind: "workflow",
  active: true,
  installations: [
    {
      installation_id: "0d6f6f0e-0000-4000-8000-000000000001",
      scope: "company",
    },
  ],
};
const OVERVIEW: AgentsOverview = {
  agents: [],
  facts: 0,
  agreements: 0,
  remembered: 0,
  documents: 0,
  own_knowledge: {},
  own_default: [],
};

const json = (data: unknown, status = 200) =>
  new Response(JSON.stringify(data), { status });

let connected: { data: AiClient[]; agentConnected: boolean };
let skills: () => Response;
const paths = () => mocks.apiFetch.mock.calls.map(([path]) => path as string);
const reads = (path: string) => paths().filter((p) => p === path).length;

beforeEach(() => {
  sessionStorage.clear();
  localStorage.clear();
  localStorage.setItem(INTRO_SEEN, "true");
  connected = { data: [], agentConnected: false };
  skills = () => json({ data: [OWN] });
  mocks.openAiConnector.mockReset();
  mocks.writeText.mockReset().mockResolvedValue(undefined);
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: { writeText: mocks.writeText },
  });
  mocks.apiFetch.mockReset().mockImplementation(async (path: string) => {
    if (path === "/ai/connections") return json(connected);
    if (path === "/skills") return skills();
    if (path === "/skills/usage") return json({ data: {} });
    if (path === "/agents/knowledge") return json({ data: [] });
    if (path.startsWith("/agents?client=")) return json({ data: OVERVIEW });
    throw new Error(`no answer for ${path}`);
  });
});
afterEach(cleanup);

async function mount({
  at = "/skills",
  role = "owner",
  knowledgeOnly = false,
}: {
  at?: string;
  role?: string;
  knowledgeOnly?: boolean;
} = {}) {
  const company = {
    company: { id: "c1", name: "Acme AB", entity_type: "aktiebolag" },
    role,
    companies: [],
    capabilities: [],
  } as unknown as CompanyContextValue;
  const router = createRouter({
    history: createMemoryHistory({ initialEntries: [at] }),
    routeTree: createRootRoute({
      component: () => (
        <QueryClientProvider
          client={
            new QueryClient({ defaultOptions: { queries: { retry: false } } })
          }
        >
          <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
            <CompanyProvider value={company}>
              <SkillsPage knowledgeOnly={knowledgeOnly} />
            </CompanyProvider>
          </IntlProvider>
        </QueryClientProvider>
      ),
      notFoundComponent: () => null,
    }),
  });
  render(<RouterProvider router={router} />);
  await waitFor(() =>
    expect(document.querySelector("[data-state]")).toBeTruthy(),
  );
}
const state = () =>
  document.querySelector("[data-state]")?.getAttribute("data-state");
const press = async (name: string) =>
  fireEvent.click(await screen.findByRole("button", { name }));
async function create(item: string) {
  fireEvent.keyDown(
    await screen.findByRole("button", { name: T.create_button }),
    { key: "Enter" },
  );
  fireEvent.click(await screen.findByRole("menuitem", { name: item }));
}

describe("the connection on the catalogue's page", () => {
  it("connects Claude: its add-connector page, then open once the user is back", async () => {
    await mount();
    await press(T.connect_client.replace("{client}", "Claude"));
    expect(state()).toBe("waiting");
    expect(mocks.openAiConnector).toHaveBeenCalledTimes(1);
    expect(mocks.openAiConnector.mock.calls[0][0]).toContain("claude.ai");
    expect(screen.getByText(T.wait_claude_title)).toBeTruthy();
    expect(screen.queryByLabelText(T.server_address)).toBeNull();

    await press(T.open_client.replace("{client}", "Claude"));
    expect(mocks.openAiConnector).toHaveBeenCalledTimes(2);
    expect(mocks.openAiConnector.mock.calls[1]).toEqual(
      mocks.openAiConnector.mock.calls[0],
    );

    await press(T.check_again);
    expect(
      screen.getByText(T.still_waiting.replace("{client}", "Claude")),
    ).toBeTruthy();
    expect(state()).toBe("waiting");

    // One read at a time: the one "Jag har kopplat" started answers first.
    await act(() => new Promise((resolve) => setTimeout(resolve)));
    connected = { data: ["claude"], agentConnected: true };
    fireEvent.focus(window);
    await waitFor(() => expect(state()).toBe("open"));
    expect(screen.queryByText(T.wait_claude_title)).toBeNull();
    expect(screen.queryByText(T.connect_title)).toBeNull();
  });

  it("gives ChatGPT the address to paste before anything opens, and says when it could not copy", async () => {
    await mount();
    await press("ChatGPT");
    expect(mocks.openAiConnector).not.toHaveBeenCalled();
    const address = screen.getByLabelText(T.server_address).textContent;
    expect(address).toMatch(/^http.*tool_namespace=/);
    expect(
      screen.getByText(T.step_2_chatgpt.replace("{appName}", "Fortknox")),
    ).toBeTruthy();

    await press(T.copy);
    await screen.findByRole("button", { name: T.copied });
    expect(mocks.writeText).toHaveBeenCalledWith(address);
    mocks.writeText.mockRejectedValue(new Error("denied"));
    await press(T.copied);
    expect(await screen.findByText(T.copy_failed)).toBeTruthy();

    await waitFor(() => expect(paths()).toContain("/agents?client=chatgpt"));
    await press(T.cancel);
    expect(state()).toBe("locked");
    expect(screen.getByText(T.connect_title)).toBeTruthy();
  });

  it("is open for an agent that names no client, and hands its work to Claude", async () => {
    connected = { data: [], agentConnected: true };
    await mount();
    await waitFor(() => expect(state()).toBe("open"));
    expect(screen.queryByText(T.connect_title)).toBeNull();
    await create(T.create_with.replace("{client}", "Claude"));
    const [url] = mocks.openAiConnector.mock.calls[0];
    expect(new URL(url).searchParams.get("q")).toBe(T.create_prompt_workflow);
  });

  it("creates in the AI that is connected, on the kind in view", async () => {
    connected = { data: ["grok"], agentConnected: true };
    await mount({ at: "/skills?typ=analyser" });
    await waitFor(() => expect(paths()).toContain("/agents?client=grok"));
    await create(T.create_with.replace("{client}", "Grok"));
    const url = new URL(mocks.openAiConnector.mock.calls[0][0]);
    expect(url.hostname).toContain("grok");
    expect(url.searchParams.get("q")).toBe(T.create_prompt_analysis);
  });

  it("asks for a connection before it creates with an AI", async () => {
    await mount();
    await screen.findByText(T.connect_title);
    await create(T.create_with.replace("{client}", "Claude"));
    expect(mocks.openAiConnector).not.toHaveBeenCalled();
    const gate = await screen.findByRole("dialog", {
      name: T.creator.gate_title,
    });
    fireEvent.click(
      within(gate).getByRole("button", {
        name: T.connect_client.replace("{client}", "Grok"),
      }),
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(state()).toBe("waiting");
    expect(screen.getByLabelText(T.server_address)).toBeTruthy();
  });

  it("keeps the connection's address on top of the company's own list", async () => {
    await mount({ at: "/skills?vy=egna" });
    await screen.findByRole("link", { name: OWN.name });
    expect(screen.queryByText(T.connect_title)).toBeNull();
    await create(T.create_with.replace("{client}", "Claude"));
    await press(T.connect_client.replace("{client}", "ChatGPT"));
    expect(screen.getByLabelText(T.server_address)).toBeTruthy();
    expect(screen.getByRole("link", { name: OWN.name })).toBeTruthy();
  });

  it("asks again when the user comes back, and not after the page is left", async () => {
    await mount();
    await waitFor(() => expect(state()).toBe("locked"));
    const before = reads("/ai/connections");
    mocks.apiFetch.mockImplementation(() => new Promise(() => {}));
    document.dispatchEvent(new Event("visibilitychange", { bubbles: true }));
    await waitFor(() => expect(reads("/ai/connections")).toBe(before + 1));
    cleanup();
    fireEvent.focus(window);
    document.dispatchEvent(new Event("visibilitychange", { bubbles: true }));
    expect(reads("/ai/connections")).toBe(before + 1);
    // The read that was out is given up.
    const [, init] = mocks.apiFetch.mock.calls
      .filter(([path]) => path === "/ai/connections")
      .at(-1)!;
    expect(init.signal.aborted).toBe(true);
  });

  it("shows neither open nor locked when the connection could not be read", async () => {
    const answer = mocks.apiFetch.getMockImplementation()!;
    mocks.apiFetch.mockImplementation(async (path: string) =>
      path === "/ai/connections" ? json({}, 500) : answer(path),
    );
    await mount();
    await screen.findByRole("table");
    expect(state()).toBe("loading");
    expect(screen.queryByText(T.connect_title)).toBeNull();
  });
});

describe("the catalogue's page", () => {
  it("says the list could not be loaded, and tries again", async () => {
    skills = () => json({}, 500);
    await mount({ at: "/skills?vy=egna" });
    expect(await screen.findByText(T.load_failed)).toBeTruthy();
    skills = () => json({ data: [OWN] });
    await press(T.retry);
    expect(await screen.findByRole("link", { name: OWN.name })).toBeTruthy();
    expect(screen.queryByText(T.load_failed)).toBeNull();
  });

  it("keeps the list it has when a later read fails", async () => {
    await mount({ at: "/skills?vy=egna" });
    await screen.findByRole("link", { name: OWN.name });
    skills = () => json({}, 500);
    document.dispatchEvent(new Event("visibilitychange", { bubbles: true }));
    expect(await screen.findByText(sv.common.refresh_failed)).toBeTruthy();
    expect(screen.getByRole("link", { name: OWN.name })).toBeTruthy();
    expect(screen.queryByText(T.load_failed)).toBeNull();
  });

  it("explains the three kinds on the first visit", async () => {
    localStorage.clear();
    await mount();
    await press(T.intro_close);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(localStorage.getItem(INTRO_SEEN)).toBe("true");
  });

  it("is the knowledge alone, under that name, when that is all it is for", async () => {
    localStorage.clear();
    await mount({ knowledgeOnly: true });
    expect(
      await screen.findByRole("heading", { level: 1, name: T.kind_rules }),
    ).toBeTruthy();
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.queryByRole("button", { name: T.create_button })).toBeNull();
    expect(screen.queryByText(T.view_own)).toBeNull();
  });

  it("tells a viewer why nothing can be created", async () => {
    await mount({ role: "viewer" });
    expect(await screen.findByText(T.viewer_note)).toBeTruthy();
    expect(
      screen
        .getByRole("button", { name: T.create_button })
        .hasAttribute("disabled"),
    ).toBe(true);
  });
});
