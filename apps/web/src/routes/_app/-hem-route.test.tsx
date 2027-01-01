// @vitest-environment jsdom
import { QueryClientProvider, useQueryClient } from "@tanstack/react-query";
import type { RouteComponent } from "@tanstack/react-router";
import { act, cleanup, render, waitFor } from "@testing-library/react";
import { type ReactNode, Suspense } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { DashboardContext } from "@/lib/dashboard/context";
import { resolveDashboardShell } from "@/lib/dashboard/context";
import { PAGE_READ } from "@/lib/navigation/app-router";
import sv from "@/messages/sv.json";
import { makeQueryClient } from "@/providers/react-query";
import { Route } from "@/routes/_app/index";

/**
 * Hem's route (workspace.web.01). Accounted's own cases of page.tsx and hem-sections.tsx run against the reads in
 * services/api's test_hem.py; here is what the web keeps of them: which section is mounted when, and with what.
 */
type Props = Record<string, unknown> & { afterHeadline?: ReactNode };
const mocks = vi.hoisted(() => ({
  apiFetch: vi.fn(),
  replace: vi.fn(),
  query: "",
  attGora: vi.fn(),
  checklist: vi.fn(),
  notices: vi.fn(),
  firstThing: vi.fn(),
}));
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch: mocks.apiFetch }));
vi.mock("@/lib/navigation/app-router", async (original) => ({
  ...(await original<typeof import("@/lib/navigation/app-router")>()),
  useAppRouter: () => ({ replace: mocks.replace, push: vi.fn() }),
}));
vi.mock("@/lib/navigation/use-search-params", () => ({
  useSearchParams: () => new URLSearchParams(mocks.query),
  usePathname: () => "/",
}));
vi.mock("@/contexts/CompanyContext", () => ({
  useCompany: () => ({ company: { id: "company-1" } }),
}));
vi.mock("@/components/auth/HrefLink", () => ({
  Link: ({ children, ...props }: Props & { children?: ReactNode }) => (
    <a {...props}>{children}</a>
  ),
}));
vi.mock("@tanstack/react-router", async (original) => ({
  ...(await original<typeof import("@tanstack/react-router")>()),
  Link: ({ to, children }: { to: string; children?: ReactNode }) => (
    <a href={to}>{children}</a>
  ),
}));
vi.mock("@/components/dashboard/AttGoraSection", () => ({
  default: (props: Props & { facts?: ReactNode; resume?: ReactNode }) => {
    mocks.attGora(props);
    return (
      <div>
        panes
        {props.facts}
        {props.afterHeadline}
      </div>
    );
  },
}));
vi.mock("@/components/onboarding/NewUserChecklist", () => ({
  default: (props: Props) => {
    mocks.checklist(props);
    return <div>checklist</div>;
  },
}));
vi.mock("@/components/dashboard/HemNotices", () => ({
  HemNotices: (props: Props) => {
    mocks.notices(props);
    return <div>notices</div>;
  },
}));
vi.mock("@/components/dashboard/HemDone", () => ({
  HemDone: () => <div>done</div>,
}));

vi.mock("@/components/dashboard/HemFirstThing", () => ({
  HemFirstThing: (props: Props) => {
    mocks.firstThing(props);
    return <div>first thing</div>;
  },
}));
vi.mock("@/components/dashboard/HemQuestionFirst", async () => {
  const { useState } = await import("react");
  return {
    // Keeps what it started with, as the walk does.
    HemQuestionFirst: ({
      questions,
    }: {
      questions: { question: string }[];
    }) => {
      const [first] = useState(questions[0]?.question);
      return <div>{`walk ${first}`}</div>;
    },
  };
});

const SHELL = {
  redirect: null,
  initialSetup: { path: null, completedAt: null, dismissedAt: null },
  setupOpen: true,
  vatRegistered: true,
  momsPeriod: "quarterly",
  hasSkatteverketConnected: false,
  aiConnection: { connected: true, clients: ["claude"] },
  firstTaskClient: "claude",
  firstThingEnabled: false,
};
const PANES = {
  todayIso: "2026-10-28",
  worklist: { counts: {}, total: 7 },
  missingUnderlag: { total: 0, sampled: 0, top: null },
  resumeItems: [],
  bankConnections: [
    {
      id: "b1",
      bank_name: "SEB",
      consent_expires: new Date(Date.now() + 5 * 86_400_000).toISOString(),
    },
    { id: "b2", bank_name: "Nordea", consent_expires: null },
  ],
  nextDeadline: { title: "AGI oktober", due_date: "2026-10-29" },
};
const CHECKLIST = {
  hasSIEImport: true,
  hasBankConnected: false,
  nextVatDueDate: "2026-11-12",
  skippedSteps: ["receipts"],
  sieSweep: null,
};

function serve(over: Record<string, unknown> = {}) {
  const answers: Record<string, unknown> = {
    "/hem": SHELL,
    "/hem/notices": [{ id: "n1" }],
    "/hem/checklist": CHECKLIST,
    "/hem/panes": PANES,
    ...over,
  };
  mocks.apiFetch.mockImplementation(async (path: string) => {
    const data = answers[path.split("?")[0] as string];
    return new Response(JSON.stringify({ data }));
  });
}

let client: ReturnType<typeof useQueryClient>;
function Grab() {
  client = useQueryClient();
  return null;
}

async function open() {
  const Page = Route.options.component as RouteComponent & {
    preload?: () => Promise<unknown>;
  };
  await Page.preload?.();
  return render(
    <QueryClientProvider client={makeQueryClient()}>
      <Grab />
      <IntlProvider locale="sv" messages={sv}>
        <Suspense>
          <Page />
        </Suspense>
      </IntlProvider>
    </QueryClientProvider>,
  );
}
const asked = () => mocks.apiFetch.mock.calls.map(([path]) => path as string);

describe("Hem", () => {
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    mocks.query = "";
    // biome-ignore lint/suspicious/noDocumentCookie: clears the cookie under test
    document.cookie = "gnubok-company-picked=; path=/; max-age=0";
  });

  it("an invoicer is sent to the invoices by the layout, before the page and its reads are mounted", () => {
    const context = (role: string) =>
      ({
        shell: "company",
        bounceUrl: null,
        activeCompanyHomed: true,
        companyContext: { role },
      }) as unknown as DashboardContext;
    expect(resolveDashboardShell(context("invoicer"), "/")).toEqual({
      kind: "redirect",
      to: "/invoices",
    });
    expect(resolveDashboardShell(context("owner"), "/").kind).toBe("render");
  });

  it("follows the gate's redirect and mounts no section", async () => {
    serve({ "/hem": { redirect: "/byra" } });
    await open();
    await waitFor(() => expect(mocks.replace).toHaveBeenCalledWith("/byra"));
    expect(asked()).toEqual(["/hem?company_picked=false"]);
  });

  it("says when the person entered this company themselves", async () => {
    // biome-ignore lint/suspicious/noDocumentCookie: the marker the company switch leaves
    document.cookie = "gnubok-company-picked=1; path=/";
    serve();
    await open();
    await waitFor(() => expect(asked()).toContain("/hem?company_picked=true"));
  });

  it("draws the notice line, the panes and Kom igång while the setup is open", async () => {
    serve();
    const view = await open();
    await view.findByText("checklist");
    expect(await view.findByText("notices")).toBeTruthy();
    expect(asked()).toContain(
      "/hem/panes?view=hem&setup_open=true&skatteverket_connected=false",
    );
    expect(mocks.checklist.mock.lastCall?.[0]).toMatchObject({
      hasBookkeepingImported: true,
      hasMcpKey: true,
      skippedSteps: ["receipts"],
      vatLine: { kind: "date", dueDate: "2026-11-12" },
    });
    expect(mocks.attGora.mock.lastCall?.[0]).toMatchObject({
      view: "hem",
      worklist: PANES.worklist,
      showKopplingar: false,
      firstTaskClient: "claude",
      expiringBankConnections: [{ id: "b1", bank_name: "SEB", days_left: 5 }],
    });
    // Due tomorrow is said in words.
    expect(view.container.textContent).toContain(
      `${sv.hem.next_deadline}${sv.hem.next_deadline_tomorrow}, AGI oktober`,
    );
  });

  it("leaves Kom igång out, unread, once the setup is closed", async () => {
    serve({ "/hem": { ...SHELL, setupOpen: false } });
    const view = await open();
    await view.findByText("panes", { exact: false });
    expect(asked()).not.toContain("/hem/checklist");
    expect(mocks.attGora.mock.lastCall?.[0]).toMatchObject({
      showKopplingar: true,
      afterHeadline: null,
    });
  });

  it("counts nobody could read are incomplete, never all done", async () => {
    serve({ "/hem/panes": { ...PANES, worklist: null } });
    const view = await open();
    await view.findByText("panes", { exact: false });
    const worklist = mocks.attGora.mock.lastCall?.[0].worklist;
    expect(worklist.incomplete).toBe(true);
    expect(worklist.counts.book_transaction).toBe(0);
  });

  it("Börja opens on its step, under Hem, without the notice line", async () => {
    mocks.query = "vy=borja&steg=attest";
    serve();
    const view = await open();
    await view.findByText("panes", { exact: false });
    expect(mocks.attGora.mock.lastCall?.[0]).toMatchObject({
      view: "borja",
      initialStep: "attest",
      resume: null,
    });
    expect(view.getByText(sv.hem.title).closest("a")).toBeTruthy();
    expect(asked()).not.toContain("/hem/notices");
    expect(asked()).not.toContain("/hem/checklist");
  });

  it("Gjort reads no pane", async () => {
    mocks.query = "vy=gjort";
    serve();
    const view = await open();
    await view.findByText("done");
    expect(asked()).toEqual(["/hem?company_picked=false"]);
  });

  it("a refresh re-reads the page and hands the panes a new worklist, even an equal one", async () => {
    serve();
    const view = await open();
    await view.findByText("panes", { exact: false });
    const before = mocks.attGora.mock.lastCall?.[0].worklist;
    const reads = asked().length;
    await act(() => client.invalidateQueries({ queryKey: [PAGE_READ] }));
    expect(asked().length).toBe(reads + 4);
    const latest = () => mocks.attGora.mock.lastCall?.[0].worklist;
    await waitFor(() => expect(latest()).not.toBe(before));
    expect(latest()).toEqual(before);
  });

  describe("for a person in the first-thing rollout", () => {
    const rollout = (answer: unknown, over: Record<string, unknown> = {}) =>
      serve({
        "/hem": { ...SHELL, setupOpen: false, firstThingEnabled: true },
        "/hem/first-thing": answer,
        ...over,
      });
    const FIRST = {
      view: "first_thing",
      kind: "connect_bank",
      lead: "books",
      after: [],
      clients: [],
      inboxHref: "/inkorg",
      proposals: 0,
      readingAnswers: false,
    };

    it("a new company opens on its first thing under the notice line, without the panes", async () => {
      rollout(FIRST);
      const view = await open();
      await view.findByText("first thing");
      expect(view.getByText("notices")).toBeTruthy();
      expect(view.queryByText("panes", { exact: false })).toBeNull();
      expect(asked()).toContain("/hem/first-thing?ai_client_connected=true");
      expect(asked().some((path) => path.startsWith("/hem/panes"))).toBe(false);
      const { view: _view, ...facts } = FIRST;
      expect(mocks.firstThing.mock.lastCall?.[0]).toEqual({
        ...facts,
        companyId: "company-1",
        bankHref: "/import?mode=psd2",
        bankFileHref: "/import?mode=bank",
      });
    });

    it("everyone else in it gets the usual Hem", async () => {
      rollout({ view: "hem" });
      const view = await open();
      await view.findByText("panes", { exact: false });
      expect(view.queryByText("first thing")).toBeNull();
    });

    it("a person outside it asks for no first thing", async () => {
      serve();
      const view = await open();
      await view.findByText("panes", { exact: false });
      expect(asked().some((path) => path.includes("first-thing"))).toBe(false);
    });

    it("the views under Hem are never replaced", async () => {
      mocks.query = "vy=borja";
      rollout(FIRST);
      const view = await open();
      await view.findByText("panes", { exact: false });
      expect(asked().some((path) => path.includes("first-thing"))).toBe(false);
    });

    it("a refresh keeps the walk; a new visit starts on the questions still open", async () => {
      const walk = (question: string) => ({
        view: "questions",
        questions: [{ question_id: question, question }],
      });
      rollout(walk("one"));
      const view = await open();
      await view.findByText("walk one");
      rollout(walk("two"));
      const reads = asked().length;
      await act(() => client.invalidateQueries({ queryKey: [PAGE_READ] }));
      expect(asked().length).toBeGreaterThan(reads);
      expect(view.getByText("walk one")).toBeTruthy();
      const shared = client;
      view.unmount();
      await new Promise((resolve) => setTimeout(resolve, 0));
      expect(
        shared
          .getQueryCache()
          .getAll()
          .some((query) => String(query.queryKey[2]).includes("first-thing")),
      ).toBe(false);
    });
  });
});
