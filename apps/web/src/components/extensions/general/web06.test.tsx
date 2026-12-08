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
} from "@testing-library/react";
import type { ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  type CompanyContextValue,
  CompanyProvider,
} from "@/contexts/CompanyContext";
import type { ArrivalSummary } from "@/lib/intake/arrivals";
import sv from "@/messages/sv.json";
import { InboxArrivalProvenance } from "./InboxArrivalProvenance";
import MigratedDeductionCard from "./MigratedDeductionCard";
import MigratedDeductionPointer from "./MigratedDeductionPointer";
import type { DeductionBackfillReport } from "./use-migrated-deduction";

// MigratedDeductionCard, MigratedDeductionPointer, use-migrated-deduction and InboxArrivalProvenance
// (integrations_core.web.06). Accounted had no tests of these components; these pin what each promises: a failed or
// absent route reads as "not applicable" (the step stays hidden) or as the fallback provenance, and the routes are
// the API's paths without /api.

const COMPANY: CompanyContextValue = {
  company: { id: "c1", name: "Acme AB", entity_type: "aktiebolag" },
  role: "owner",
  companies: [],
  isTeamMember: false,
  team: null,
  isSandbox: false,
  capabilities: [],
  assistantAvailable: true,
  trialEndsAt: null,
  entitlementState: "paid",
  trialExpiredAt: null,
};

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

type Route = (method: string, path: string, body: unknown) => Response;

/** A fetch double that answers by path, for both apiFetch (a Request) and the plain fetch(url, init) helpers. */
function stubApi(route: Route) {
  const calls: Array<{ method: string; path: string; body: unknown }> = [];
  const fetchMock = vi.fn(
    async (input: RequestInfo | URL, init?: RequestInit) => {
      const request = input instanceof Request ? input : null;
      const url = new URL(request ? request.url : String(input));
      const method = request ? request.method : (init?.method ?? "GET");
      const text = request ? await request.text() : (init?.body as string);
      const body = text ? JSON.parse(text) : null;
      calls.push({ method, path: url.pathname, body });
      return route(method, url.pathname, body);
    },
  );
  vi.stubGlobal("fetch", fetchMock);
  return calls;
}

async function renderInApp(
  ui: ReactNode,
  company: CompanyContextValue = COMPANY,
) {
  const root = createRootRoute({ component: () => <>{ui}</> });
  const router = createRouter({
    routeTree: root,
    history: createMemoryHistory({ initialEntries: ["/"] }),
  });
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <IntlProvider locale="sv" messages={sv} onError={() => {}}>
        <CompanyProvider value={company}>
          <RouterProvider router={router} />
        </CompanyProvider>
      </IntlProvider>
    </QueryClientProvider>,
  );
  await act(() => router.load());
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

const STATUS_PATH = "/extensions/ext/arcim-migration/deduction-backfill";

function bucket(count: number, amount: number) {
  return { count, amount };
}

function report(
  overrides: Partial<DeductionBackfillReport> = {},
): DeductionBackfillReport {
  return {
    mode: "preview",
    complete: true,
    stopReason: null,
    candidates: 3,
    processed: 3,
    buckets: {
      apply_unpaid: bucket(2, 1500),
      apply_partially_paid: bucket(0, 0),
      apply_paid: bucket(1, 2000.5),
      status_only: bucket(0, 0),
      review: bucket(0, 0),
      double_request: bucket(0, 0),
    },
    skipped: {},
    review: [],
    doubleRequests: [],
    applied: { invoices: 0, amount: 0, statusRepaired: 0 },
    failures: [],
    ...overrides,
  };
}

describe("MigratedDeductionPointer", () => {
  it("renders nothing while the route is absent", async () => {
    const calls = stubApi(() => json({ error: "Not found" }, 404));
    await renderInApp(<MigratedDeductionPointer />);
    await waitFor(() => expect(calls).toHaveLength(1));
    expect(calls[0]!.path).toBe(STATUS_PATH);
    expect(screen.queryByRole("link")).toBeNull();
  });

  it("points at /import when the step applies", async () => {
    stubApi(() => json({ data: { applicable: true, importRunning: false } }));
    await renderInApp(<MigratedDeductionPointer />);
    const link = await screen.findByRole("link");
    expect(link.getAttribute("href")).toBe("/import");
  });
});

describe("MigratedDeductionCard", () => {
  it("stays hidden when the step does not apply", async () => {
    const calls = stubApi(() =>
      json({ data: { applicable: false, importRunning: false } }),
    );
    await renderInApp(<MigratedDeductionCard />);
    await waitFor(() => expect(calls).toHaveLength(1));
    expect(screen.queryByText(sv.migrated_deduction.title)).toBeNull();
  });

  it("previews, then offers apply with the plan in the table", async () => {
    const calls = stubApi((method) =>
      method === "POST"
        ? json({ data: report() })
        : json({ data: { applicable: true, importRunning: false } }),
    );
    await renderInApp(<MigratedDeductionCard />);
    fireEvent.click(await screen.findByText(sv.migrated_deduction.preview));
    await screen.findByText(sv.migrated_deduction.bucket_apply_unpaid);
    const post = calls.find((call) => call.method === "POST")!;
    expect(post.path).toBe(STATUS_PATH);
    expect(post.body).toEqual({ mode: "preview" });
    expect(screen.getByText("1 500")).toBeTruthy();
    expect(screen.getByText("2 000,50")).toBeTruthy();
    expect(screen.getByText(sv.migrated_deduction.apply)).toBeTruthy();
  });

  it("shows no write controls to a viewer", async () => {
    stubApi(() => json({ data: { applicable: true, importRunning: false } }));
    await renderInApp(<MigratedDeductionCard />, {
      ...COMPANY,
      role: "viewer",
    });
    await screen.findByText(sv.migrated_deduction.title);
    expect(screen.queryByText(sv.migrated_deduction.preview)).toBeNull();
  });

  it("says the move is still running and blocks the run", async () => {
    stubApi(() => json({ data: { applicable: true, importRunning: true } }));
    await renderInApp(<MigratedDeductionCard />);
    await screen.findByText(sv.migrated_deduction.import_running);
    const preview = screen
      .getByText(sv.migrated_deduction.preview)
      .closest("button")!;
    expect(preview.disabled).toBe(true);
  });
});

function arrival(overrides: Partial<ArrivalSummary> = {}): ArrivalSummary {
  return {
    id: "arrival-1",
    source: "upload",
    received_at: "2026-11-20T10:00:00Z",
    sender: {},
    subject: null,
    message_text: null,
    fetched_by: { user_id: "user-1" },
    has_original: false,
    original_mime: null,
    original_size: null,
    original_file_name: null,
    original_url: null,
    outputs: [],
    ...overrides,
  };
}

const day = (iso: string) => iso.slice(0, 10);

describe("InboxArrivalProvenance", () => {
  it("renders the fallback when the arrivals read fails", async () => {
    const calls = stubApi(() => json({ error: "boom" }, 500));
    await renderInApp(
      <InboxArrivalProvenance documentId="doc-1" fallback={<p>fallback</p>} />,
    );
    await waitFor(() =>
      expect(calls.map((c) => c.path)).toContain("/documents/doc-1/arrivals"),
    );
    expect(screen.getByText("fallback")).toBeTruthy();
  });

  it("says the signed-in user uploaded it, and where else it came from", async () => {
    stubApi((_method, path) =>
      path === "/v1/auth/me"
        ? json({ id: "user-1", email: "a@b.se", timezone: null })
        : json({
            data: [
              arrival(),
              arrival({
                id: "arrival-2",
                source: "intake_email",
                received_at: "2026-11-21T10:00:00Z",
              }),
            ],
          }),
    );
    await renderInApp(
      <InboxArrivalProvenance
        documentId="doc-1"
        fallback={<p>fallback</p>}
        formatDate={day}
      />,
    );
    expect(
      await screen.findByText("Uppladdad av dig · 2026-11-20"),
    ).toBeTruthy();
    expect(screen.getByText("Kom även via inkorgsadressen")).toBeTruthy();
    expect(screen.queryByText("fallback")).toBeNull();
  });

  it("shows only the sender's note in the note variant", async () => {
    stubApi(() =>
      json({
        data: [arrival({ source: "partner_api", message_text: "Hej, kvitto" })],
      }),
    );
    await renderInApp(
      <InboxArrivalProvenance documentId="doc-1" variant="note" />,
    );
    expect(await screen.findByText("Hej, kvitto")).toBeTruthy();
    expect(screen.getByText(sv.inbox_arrivals.note_label)).toBeTruthy();
  });

  it("opens the original of a kept mail with its download", async () => {
    stubApi((_method, path) =>
      path === "/v1/auth/me"
        ? json({ id: "user-1", email: null, timezone: null })
        : json({
            data: [
              arrival({
                source: "intake_email",
                sender: { from: "Lev AB <f@lev.se>" },
                has_original: true,
                original_mime: "message/rfc822",
                original_file_name: "mail.eml",
                original_url: "https://storage.example/mail.eml",
                message_text: "Faktura bifogad",
              }),
            ],
          }),
    );
    await renderInApp(
      <InboxArrivalProvenance documentId="doc-1" formatDate={day} />,
    );
    fireEvent.click(await screen.findByText(sv.inbox_arrivals.show_original));
    expect(await screen.findByText("Faktura bifogad")).toBeTruthy();
    const download = screen
      .getByText(sv.inbox_arrivals.mail_download)
      .closest("a")!;
    expect(download.getAttribute("href")).toBe(
      "https://storage.example/mail.eml",
    );
  });
});
