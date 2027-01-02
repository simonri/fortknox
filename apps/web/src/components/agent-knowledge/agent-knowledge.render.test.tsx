// @vitest-environment jsdom
import {
  createMemoryHistory,
  createRootRoute,
  createRouter,
  RouterContextProvider,
} from "@tanstack/react-router";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import type { ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import AgentAvatar from "@/components/agent/AgentAvatar";
import sv from "@/messages/sv.json";
import { AgentFactsPanel } from "./AgentFactsPanel";
import { AgentKnowledgePanel } from "./AgentKnowledgePanel";

/** Fortknox-only: Accounted has no test of these components. */
const mocks = vi.hoisted(() => ({
  apiFetch: vi.fn(),
  canWrite: true,
}));
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch: mocks.apiFetch }));
vi.mock("@/components/ui/viewer-lock", () => ({
  useViewerLock: () => ({ canWrite: mocks.canWrite, lockedTitle: undefined }),
}));

function show(ui: ReactNode) {
  const router = createRouter({
    routeTree: createRootRoute(),
    history: createMemoryHistory(),
  });
  return render(
    <IntlProvider locale="sv" timeZone="Europe/Stockholm" messages={sv}>
      <RouterContextProvider router={router as never}>
        {ui}
      </RouterContextProvider>
    </IntlProvider>,
  ).container;
}

const t = sv.agentKnowledge;

beforeEach(() => {
  mocks.apiFetch.mockReset();
  mocks.canWrite = true;
});
afterEach(cleanup);

const payload = (entries: number) => ({
  context: {
    meta: {
      coverage: { posted_entries_window: entries },
      computed_at: "2026-12-30T10:00:00Z",
    },
    explicit_rules: [],
    vat_profile: {
      registered: true,
      moms_period: "quarterly",
      treatments_used_12m: [],
    },
    conventions: {
      accounting_method: "accrual",
      voucher_series_in_use: ["A", "B"],
      salary_run_active: false,
      typical_booking_lag_days: 4,
    },
  },
  deep: { counterparty_entities: [], supplier_entities: [] },
  competence: {
    atoms: [
      {
        id: "vertical/x",
        tier: "vertical",
        title: "X",
        description: "",
        active: false,
      },
    ],
    facts: [
      {
        id: "f-1",
        kind: "preference",
        content: "Bokför på B-serien",
        source: "user_taught",
        is_pinned: true,
      },
    ],
    factsActiveTotal: 4,
  },
  companyName: "Bolaget AB",
});

describe("AgentKnowledgePanel", () => {
  it("shows the bookkeeping profile once the company has booked", async () => {
    mocks.apiFetch.mockResolvedValue(Response.json({ data: payload(12) }));
    const page = show(<AgentKnowledgePanel />);
    await screen.findByText(t.tab_config);
    expect(mocks.apiFetch).toHaveBeenCalledWith("/agent/knowledge");
    for (const text of [t.method_accrual, t.period_quarterly, "A, B"]) {
      expect(page.textContent).toContain(text);
    }
    expect(page.textContent).toContain("30 dec. 2026");
    cleanup();
    mocks.apiFetch.mockResolvedValue(Response.json({ data: payload(12) }));
    show(<AgentKnowledgePanel heading={false} />);
    await screen.findByText(t.vat_title);
    expect(screen.queryByText(t.tab_config)).toBeNull();
  });

  it("shows competence and facts before the first booking", async () => {
    mocks.apiFetch.mockResolvedValue(Response.json({ data: payload(0) }));
    const page = show(<AgentKnowledgePanel />);
    await screen.findByText(t.empty_title);
    expect(page.textContent).toContain(t.badge_dormant);
    expect(page.textContent).toContain("Bokför på B-serien");
    expect(page.textContent).toContain(
      `${t.kind_preference} · ${t.source_user_taught}`,
    );
    expect(page.textContent).toContain(t.facts_more.replace("{n}", "3"));
    expect(
      screen.getByText(t.facts_manage).closest("a")?.getAttribute("href"),
    ).toBe("/wiki?view=memory");
  });

  it("reads again after a failure", async () => {
    mocks.apiFetch.mockResolvedValueOnce(new Response(null, { status: 500 }));
    show(<AgentKnowledgePanel />);
    await screen.findByText(t.load_error_title);
    mocks.apiFetch.mockResolvedValueOnce(Response.json({ data: payload(12) }));
    fireEvent.click(screen.getByRole("button"));
    await screen.findByText(t.tab_config);
  });
});

describe("AgentFactsPanel", () => {
  const fact = {
    fact_id: "fact-1",
    predicate: "vat_period",
    label: "Momsperiod",
    value_text: "Kvartal",
    valid_from: null,
    valid_to: null,
    sys_from: "2026-12-01T00:00:00Z",
    source_kind: "extraction",
    source: {
      document_id: "doc-1",
      file_name: "beslut.pdf",
      page: 2,
      quote: null,
    },
    earlier_readings: 1,
  };

  it("is empty where Arkiv does not read the company's documents", async () => {
    mocks.apiFetch.mockResolvedValue(new Response(null, { status: 404 }));
    show(<AgentFactsPanel />);
    await screen.findByText(sv.arkiv.facts_empty_title);
    expect(mocks.apiFetch).toHaveBeenCalledWith(
      "/arkiv/facts?subject_kind=company",
    );
  });

  it("links a fact to its page and reverts it with a reason", async () => {
    mocks.apiFetch.mockImplementation(async () =>
      Response.json({ data: [fact] }),
    );
    show(<AgentFactsPanel />);
    const source = await screen.findByText("beslut.pdf, s. 2");
    expect(source.getAttribute("href")).toMatch(
      /\/documents\/doc-1\/inline#page=2$/,
    );
    fireEvent.click(screen.getByText(sv.arkiv.facts_revert));
    const send = screen.getByText(sv.arkiv.facts_revert).closest("button");
    expect(send?.disabled).toBe(true);
    fireEvent.change(
      screen.getByPlaceholderText(sv.arkiv.facts_revert_reason),
      { target: { value: "Fel period" } },
    );
    fireEvent.click(send as HTMLButtonElement);
    await waitFor(() => expect(mocks.apiFetch).toHaveBeenCalledTimes(3));
    const [path, init] = mocks.apiFetch.mock.calls[1];
    expect(path).toBe("/arkiv/facts/fact-1/revert");
    expect(init.method).toBe("POST");
    expect(JSON.parse(init.body)).toEqual({ reason: "Fel period" });
  });

  it("does not let a viewer revert", async () => {
    mocks.canWrite = false;
    mocks.apiFetch.mockResolvedValue(Response.json({ data: [fact] }));
    show(<AgentFactsPanel />);
    const revert = await screen.findByText(sv.arkiv.facts_revert);
    expect((revert as HTMLButtonElement).disabled).toBe(true);
  });
});

describe("AgentAvatar", () => {
  it("draws the chosen face, and the glyph for none or an unknown one", () => {
    const page = show(<AgentAvatar avatarId="notionists-2" alt="Anna" />);
    expect(page.querySelector("img")?.getAttribute("src")).toBe(
      "/agent-avatars/notionists-2.svg",
    );
    cleanup();
    const fallback = show(<AgentAvatar avatarId="gone" />);
    expect(fallback.querySelector("img")).toBeNull();
    expect(fallback.querySelector("svg")).not.toBeNull();
  });
});
