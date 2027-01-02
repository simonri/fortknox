// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  createBrowserHistory,
  createRootRoute,
  createRoute,
  createRouter,
  Outlet,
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
import sv from "@/messages/sv.json";

/**
 * /pending and its walk, rendered: what Fortknox's port changed of Accounted's page (the addresses, the re-read in place
 * of the realtime channel, the statuses route), and the approvals on top. Accounted pins the page's source only
 * (-pending-approve-drops-row.test.ts, -pending-refused-approval.test.ts).
 */
const mocks = vi.hoisted(() => ({
  apiFetch: vi.fn(),
  toast: vi.fn(),
  badges: vi.fn(),
  walk: vi.fn(),
}));
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch: mocks.apiFetch }));
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast: mocks.toast }),
}));
vi.mock("@/lib/hooks/use-worklist-badges", () => ({
  refreshWorklistBadges: mocks.badges,
}));
vi.mock("@/contexts/CompanyContext", () => ({
  useCompanyOptional: () => ({ company: { id: "company-1" } }),
}));
vi.mock("@/components/ui/viewer-lock", () => ({
  useViewerLock: () => ({ canWrite: true, lockedTitle: undefined }),
}));
vi.mock("@/lib/reference-data/hooks", () => ({
  useCompanySettings: () => ({ settings: null }),
  useAccounts: () => ({ accounts: [] }),
}));
vi.mock("@/components/transactions/DuplicateBookingDialog", () => ({
  default: () => null,
}));
vi.mock("@/lib/attribution/use-attribution", () => ({
  useAttribution: () => ({ format: () => "Claude" }),
}));
vi.mock("@/components/pending-operations/ProposalReview", async (original) => ({
  ...(await original<
    typeof import("@/components/pending-operations/ProposalReview")
  >()),
  ReviewWalkLoading: () => <div>walk loading</div>,
  ReviewWalk: (props: {
    op: { id: string; title: string } | null;
    gone: boolean;
    primary: { onClick: () => void } | null;
    onStep: (id: string | null) => void;
  }) => {
    mocks.walk(props);
    return (
      <div>
        <p>{props.op ? `walk: ${props.op.title}` : "walk: none"}</p>
        <button type="button" onClick={() => props.onStep("op-2")}>
          step
        </button>
        <button type="button" onClick={() => props.primary?.onClick()}>
          approve
        </button>
      </div>
    );
  },
}));

const { Route: PendingRoute } = await import("@/routes/_app/pending");
await (
  PendingRoute.options.component as unknown as {
    preload?: () => Promise<void>;
  }
).preload?.();

const proposal = (n: number, values: Record<string, unknown> = {}) => ({
  id: `op-${n}`,
  operation_type: "create_customer",
  status: "pending",
  title: `Ny kund: Kund ${n}`,
  params: { name: `Kund ${n}` },
  preview_data: { name: `Kund ${n}` },
  result_data: null,
  actor_type: "user",
  actor_label: null,
  user_id: "user-1",
  risk_level: "low",
  agent_metadata: null,
  rejection_category: null,
  operation_number: n,
  created_at: `2026-12-01T10:0${9 - n}:00Z`,
  resolved_at: null,
  ...values,
});

let waiting: ReturnType<typeof proposal>[];
let calls: string[];
/** The answer of a write, by "METHOD path"; a list read answers `waiting`. */
let answers: Record<string, () => Promise<Response>>;
const json = (body: unknown, status = 200) =>
  Promise.resolve(new Response(JSON.stringify(body), { status }));
const count = (call: string) => calls.filter((c) => c.startsWith(call)).length;

let router: ReturnType<typeof makeRouter>;
function makeRouter() {
  const root = createRootRoute({ component: Outlet });
  const pending = createRoute({
    getParentRoute: () => root,
    path: "/pending",
    component: PendingRoute.options.component,
  });
  const step = createRoute({
    getParentRoute: () => pending,
    path: "$id",
    component: () => null,
  });
  const other = createRoute({
    getParentRoute: () => root,
    path: "/invoices",
    component: () => <div>invoices</div>,
    // A page that takes a moment: the location has moved while /pending is still on screen.
    loader: () => new Promise((resolve) => setTimeout(resolve, 30)),
  });
  return createRouter({
    routeTree: root.addChildren([pending.addChildren([step]), other]),
    history: createBrowserHistory(),
  });
}

async function open(href: string) {
  window.history.replaceState(null, "", href);
  router = makeRouter();
  render(
    <IntlProvider locale="sv" messages={sv}>
      <QueryClientProvider client={new QueryClient()}>
        <RouterProvider router={router as never} />
      </QueryClientProvider>
    </IntlProvider>,
  );
}
const row = (name: string) => screen.findByRole("button", { name });

beforeEach(() => {
  waiting = [proposal(1), proposal(2), proposal(3)];
  calls = [];
  answers = {};
  vi.stubGlobal("scrollTo", vi.fn());
  mocks.apiFetch.mockImplementation(
    (path: string, init: { method?: string } = {}) => {
      const call = `${init.method ?? "GET"} ${path}`;
      calls.push(call);
      const answer = Object.entries(answers).find(([key]) =>
        call.startsWith(key),
      )?.[1];
      if (answer) return answer();
      const status = new URLSearchParams(path.split("?")[1]).get("status");
      const data = status === "pending" ? waiting : [];
      return json({
        data,
        count: data.length,
        counts: { pending: waiting.length },
      });
    },
  );
});
afterEach(() => {
  cleanup();
  router.history.destroy();
  window.sessionStorage.clear();
  vi.useRealTimers();
  vi.clearAllMocks();
});

describe("/pending", () => {
  it("lists the waiting proposals and approves one on the click", async () => {
    let commit: (response: Response) => void = () => {};
    answers["POST /pending-operations/op-1/commit"] = () =>
      new Promise((resolve) => {
        commit = resolve;
      });
    await open("/pending");
    expect(await screen.findByText("3 förslag är klara.")).toBeTruthy();
    fireEvent.click(
      within(await row("Ny kund: Kund 1")).getByRole("button", {
        name: sv.pending.approve,
      }),
    );
    // Gone before the server has answered, and only that one.
    expect(
      screen.queryByRole("button", { name: "Ny kund: Kund 1" }),
    ).toBeNull();
    expect(
      screen.getByRole("button", { name: "Ny kund: Kund 2" }),
    ).toBeTruthy();
    await waitFor(() => expect(count("POST /pending-operations/")).toBe(1));
    waiting = waiting.slice(1);
    await act(async () => commit(new Response(JSON.stringify({ data: {} }))));
    await waitFor(() => expect(count("GET /pending-operations?")).toBe(2));
    expect(mocks.toast).not.toHaveBeenCalled();
    expect(
      screen.queryByRole("button", { name: "Ny kund: Kund 1" }),
    ).toBeNull();
  });

  it("keeps a refused proposal, with what the server answered on its row", async () => {
    answers["POST /pending-operations/op-1/commit"] = () =>
      json({ error: "Kunden finns redan." }, 400);
    await open("/pending");
    fireEvent.click(
      within(await row("Ny kund: Kund 1")).getByRole("button", {
        name: sv.pending.approve,
      }),
    );
    await waitFor(() =>
      expect(mocks.toast).toHaveBeenCalledWith(
        expect.objectContaining({ variant: "destructive" }),
      ),
    );
    expect((await row("Ny kund: Kund 1")).textContent).toContain(
      "Kunden finns redan.",
    );
  });

  it("re-reads the list and the badges when the tab is looked at again, and while it is", async () => {
    await open("/pending");
    await row("Ny kund: Kund 3");
    vi.useFakeTimers();
    waiting = [proposal(4)];
    fireEvent.focus(window);
    await act(() => vi.advanceTimersByTimeAsync(500));
    expect(
      screen.getByRole("button", { name: "Ny kund: Kund 4" }),
    ).toBeTruthy();
    expect(
      screen.queryByRole("button", { name: "Ny kund: Kund 3" }),
    ).toBeNull();
    expect(mocks.badges).toHaveBeenCalledTimes(1);
  });

  it("looks up each proposal of a bulk approval whose answer never came", async () => {
    answers["POST /pending-operations/bulk-commit"] = () =>
      Promise.reject(new TypeError("Failed to fetch"));
    answers["GET /pending-operations/statuses"] = () =>
      json({
        data: [
          { id: "op-1", status: "committed" },
          { id: "op-2", status: "committing" },
        ],
      });
    await open("/pending");
    await row("Ny kund: Kund 1");
    fireEvent.click(screen.getByRole("button", { name: "Godkänn 3 förslag" }));
    fireEvent.click(
      within(await screen.findByRole("dialog")).getByRole("button", {
        name: "Godkänn 3",
      }),
    );
    const outcome = await screen.findByText(sv.pending.bulk_outcome_title);
    const dialog = outcome.closest('[role="dialog"]') as HTMLElement;
    // Oldest staged first, as the approval was sent.
    expect(calls).toContain(
      "GET /pending-operations/statuses?ids=op-3,op-2,op-1",
    );
    const items = within(dialog)
      .getAllByRole("listitem")
      .map((item) => item.textContent);
    expect(items).toHaveLength(2);
    expect(items[0]).toContain("Kund 3");
    expect(items[0]).toContain(sv.pending.bulk_outcome_unconfirmed);
    expect(items[1]).toContain("Kund 2");
    expect(items[1]).toContain(sv.pending.bulk_outcome_running);
  });
});

describe("/pending/$id", () => {
  it("walks on in the same mount, and the address follows", async () => {
    await open("/pending/op-1?vy=x");
    await screen.findByText("walk: Ny kund: Kund 1");
    const reads = count("GET /pending-operations?");
    fireEvent.click(screen.getByText("step"));
    await screen.findByText("walk: Ny kund: Kund 2");
    await waitFor(() => expect(window.location.pathname).toBe("/pending/op-2"));
    expect(window.location.search).toBe("?vy=x");
    expect(count("GET /pending-operations?")).toBe(reads);
  });

  it("goes on to the next proposal once the one on screen is approved", async () => {
    answers["POST /pending-operations/op-1/commit"] = () => json({ data: {} });
    await open("/pending/op-1");
    await screen.findByText("walk: Ny kund: Kund 1");
    waiting = waiting.slice(1);
    fireEvent.click(screen.getByText("approve"));
    await screen.findByText("walk: Ny kund: Kund 2");
    await waitFor(() => expect(window.location.pathname).toBe("/pending/op-2"));
  });

  it("opens the proposal another link names", async () => {
    await open("/pending/op-1");
    await screen.findByText("walk: Ny kund: Kund 1");
    await act(async () => router.history.push("/pending/op-3"));
    await screen.findByText("walk: Ny kund: Kund 3");
    expect(window.location.pathname).toBe("/pending/op-3");
  });

  it("lets the person leave, for a page that takes a moment", async () => {
    await open("/pending/op-1");
    await screen.findByText("walk: Ny kund: Kund 1");
    await act(async () => router.history.push("/invoices"));
    await screen.findByText("invoices");
    expect(window.location.pathname).toBe("/invoices");
  });

  it("is another mount than the list", async () => {
    await open("/pending/op-1");
    await screen.findByText("walk: Ny kund: Kund 1");
    await act(async () => router.history.push("/pending"));
    await row("Ny kund: Kund 1");
    await waitFor(() => expect(count("GET /pending-operations?")).toBe(2));
    await act(async () => router.history.push("/pending/op-2"));
    await screen.findByText("walk: Ny kund: Kund 2");
  });

  it("says when the linked proposal is not waiting any more", async () => {
    await open("/pending/op-9");
    await waitFor(() =>
      expect(mocks.walk).toHaveBeenLastCalledWith(
        expect.objectContaining({ op: null, gone: true }),
      ),
    );
  });
});
