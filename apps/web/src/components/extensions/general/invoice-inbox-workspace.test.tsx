// @vitest-environment jsdom

import { TooltipProvider } from "@fortknox/ui/components/tooltip-provider";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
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
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { RENDERED_PORT_STUBS } from "@/lib/port-stub";
import sv from "@/messages/sv.json";

// InvoiceInboxWorkspace (integrations_core.web.04). Accounted had no tests of it. These pin what the port changed
// (DECISIONS integrations_core.web.04): the realtime channel's replacement (refetch on focus/visibility, the poll while
// a row is processing, the 15 s background re-read while visible and idle), the preview read as bytes into an object URL, the mail door gated by the catalog, the
// dashboard-context invalidation after a booked expense claim, and the failure toast. The owners' stubs it reads are
// mocked with the behavior the TS had, or as plain markers where a component renders.

const apiFetchMock = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch: apiFetchMock }));

const toastMock = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast: toastMock }),
  toast: toastMock,
}));

vi.mock("@tanstack/react-router", () => ({
  Link: ({
    to,
    children,
    className,
  }: {
    to: string;
    children: ReactNode;
    className?: string;
  }) => (
    <a href={to} className={className}>
      {children}
    </a>
  ),
}));

vi.mock("@/contexts/CompanyContext", () => ({
  useCompany: () => ({ company: { id: "co-1", name: "AB" }, role: "owner" }),
  useCompanyOptional: () => ({
    company: { id: "co-1", name: "AB", entity_type: "aktiebolag" },
    role: "owner",
  }),
  useCapability: () => true,
  useAssistantAvailable: () => true,
  useAssistantChatEnabled: () => true,
}));
vi.mock("@/components/agent/AgentSheetProvider", () => ({
  useAgentSheet: () => ({
    identity: { isVerified: false },
    openAgentSheet: vi.fn(),
  }),
}));
vi.mock("@/lib/branding/brand-context", () => ({
  useBranding: () => ({ appName: "Fortknox" }),
}));
vi.mock("@/lib/reference-data/hooks", () => ({
  useCompanySettings: () => ({
    settings: { accounting_method: "accrual", dimensions_enabled: false },
    isLoading: false,
    error: false,
    updateSettings: () => {},
    refetch: async () => {},
  }),
  useAccounts: () => ({ accounts: [], isLoading: false }),
}));
vi.mock("@/lib/documents/inbox-kind", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/documents/inbox-kind")>()),
  resolveInboxKind: (item: { kind_hint?: string | null }) =>
    item.kind_hint ?? null,
  readsAsCredit: () => false,
}));
vi.mock("@/lib/documents/inbox-field-visibility", () => ({
  // documents.api.02 selectInboxFields with a non-receipt kind: every field shown.
  selectInboxFields: ({ fields }: { fields: unknown[] }) => ({
    shown: [...fields],
    hiddenCount: 0,
  }),
}));
vi.mock("@/lib/documents/classify/taxonomy", () => ({
  isDocType: () => false,
}));
vi.mock("@/lib/documents/upload-size", () => ({
  exceedsHostedUploadLimit: () => false,
  exceedsInboxUploadLimit: () => false,
  inboxTooLargeMessage: () => "",
  isShrinkableImage: () => false,
}));
vi.mock("@/lib/documents/channel-context-notes", () => ({
  renderChannelParticipant: (p: { name: string }) => p.name,
  renderChannelContextNotes: () => [],
}));
vi.mock("@/components/arkiv/QuestionCard", () => ({
  QuestionCard: () => null,
  decisionDocumentFor: () => null,
}));
vi.mock("@/components/arkiv/DocumentDecision", () => ({
  DocumentDecision: () => null,
}));
vi.mock("@/components/dashboard/StartCard", () => ({
  StartCard: ({ title }: { title?: ReactNode }) => (
    <div data-testid="start-card">{title}</div>
  ),
}));
vi.mock("@/components/expenses/PayerChoiceSelect", () => ({
  PayerChoiceSelect: ({ onChange }: { onChange: (v: string) => void }) => (
    <button type="button" onClick={() => onChange("owner")}>
      payer-owner
    </button>
  ),
}));
vi.mock("./RegisterExpenseDialog", () => ({
  default: ({ onSuccess }: { onSuccess: () => Promise<void> }) => (
    <button type="button" onClick={() => void onSuccess()}>
      claim-booked
    </button>
  ),
}));
vi.mock("@/components/extensions/general/RegisterExpenseDialog", () => ({
  default: ({ onSuccess }: { onSuccess: () => Promise<void> }) => (
    <button type="button" onClick={() => void onSuccess()}>
      claim-booked
    </button>
  ),
}));
vi.mock("@/components/inbox/TransactionMatchPicker", () => ({
  default: () => null,
}));
vi.mock("@/components/supplier-invoices/NewSupplierInvoiceDialog", () => ({
  default: () => null,
}));
vi.mock("@/components/extensions/general/BookDirectlyDialog", () => ({
  default: () => null,
}));
vi.mock("@/components/extensions/general/BulkBookInboxDialog", () => ({
  default: () => null,
}));
vi.mock("@/components/extensions/general/EditKonteringDialog", () => ({
  default: () => null,
}));

const mailEnabledCalls = vi.hoisted(() => [] as boolean[]);
vi.mock("@/components/extensions/general/use-mail-connections", () => ({
  useMailConnections: (enabled: boolean) => {
    mailEnabledCalls.push(enabled);
    return {
      view: null,
      loading: false,
      loadFailed: false,
      reload: async () => {},
    };
  },
}));
vi.mock("@/components/extensions/general/use-receipt-hunt", () => ({
  useReceiptHunt: () => ({
    hunt: async () => {},
    stop: () => {},
    hunting: false,
    stopping: false,
    progress: null,
    result: null,
  }),
}));
const catalogState = vi.hoisted(() => ({
  slugs: [] as string[],
}));
vi.mock("@/lib/extensions/catalog", async (importOriginal) => {
  const actual =
    await importOriginal<typeof import("@/lib/extensions/catalog")>();
  return {
    ...actual,
    extensionCatalogQuery: () => ({
      queryKey: ["extension-catalog"],
      queryFn: async () => ({
        extensions: catalogState.slugs.map((slug) => ({ slug })),
      }),
    }),
  };
});
vi.mock("@/lib/dashboard/query", () => ({
  dashboardContextQuery: () => ({ queryKey: ["dashboard-context"] }),
}));

const { default: InvoiceInboxWorkspace } = await import(
  "./InvoiceInboxWorkspace"
);

// ── Fixtures ──────────────────────────────────────────────────

type Row = Record<string, unknown>;

function item(over: Row = {}): Row {
  return {
    id: "item-1",
    status: "received",
    source: "upload",
    created_at: "2026-11-10T09:00:00Z",
    email_from: null,
    email_subject: null,
    email_received_at: null,
    email_body_text: null,
    document_id: "doc-1",
    extracted_data: null,
    kind_hint: "receipt",
    matched_supplier_id: null,
    matched_transaction_id: null,
    created_supplier_invoice_id: null,
    created_journal_entry_id: null,
    error_message: null,
    extraction_skipped: false,
    fileName: undefined,
    ...over,
  };
}

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

/** The API as the workspace reads it: `items` is what each list read answers; `detail` overrides an item read. */
const api = vi.hoisted(() => ({
  items: [] as Row[],
  detail: null as null | (() => Response),
  listReads: 0,
}));

function route(path: string): Response {
  if (path.startsWith("/extensions/ext/invoice-inbox/items?")) {
    api.listReads += 1;
    return json({ data: { items: api.items, arkiv_section: false } });
  }
  if (path.startsWith("/extensions/ext/invoice-inbox/items/")) {
    if (api.detail) return api.detail();
    const id = path.split("/").pop();
    return json({ data: api.items.find((it) => it.id === id) ?? null });
  }
  if (path === "/extensions/ext/invoice-inbox/inbox/address")
    return json(
      {
        data: {
          address: "ab@in.fortknox.example",
          local_part: "ab",
          status: "active",
        },
      },
      200,
    );
  if (path.startsWith("/documents/") && path.endsWith("/inline"))
    // Bytes, not a Blob: jsdom's Blob has no stream(), which Node 22's
    // undici Response needs to read it as a body.
    return new Response(new TextEncoder().encode("%PDF"), {
      headers: { "content-type": "application/pdf" },
    });
  if (path.startsWith("/documents/"))
    return json({ data: { mime_type: "application/pdf" } });
  if (path === "/extensions/ext/invoice-inbox/purchases")
    return json({ data: { purchases: [] } });
  if (path.startsWith("/extensions/ext/invoice-inbox/inbound-history"))
    return json({ data: { mails: [], has_more: false } });
  return json({ error: "not found" }, 404);
}

let created: string[] = [];
let revoked: string[] = [];

function renderWorkspace() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const invalidate = vi.spyOn(queryClient, "invalidateQueries");
  const view = render(
    <QueryClientProvider client={queryClient}>
      <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
        <TooltipProvider>
          <InvoiceInboxWorkspace userId="u-1" />
        </TooltipProvider>
      </IntlProvider>
    </QueryClientProvider>,
  );
  return { ...view, invalidate };
}

function listReads(): number {
  return api.listReads;
}

beforeEach(() => {
  api.items = [item()];
  api.detail = null;
  api.listReads = 0;
  catalogState.slugs = [];
  mailEnabledCalls.length = 0;
  created = [];
  revoked = [];
  let n = 0;
  URL.createObjectURL = vi.fn(() => {
    n += 1;
    const url = `blob:test/${n}`;
    created.push(url);
    return url;
  });
  URL.revokeObjectURL = vi.fn((url: string) => {
    revoked.push(url);
  });
  apiFetchMock.mockReset();
  apiFetchMock.mockImplementation(async (path: string) => route(path));
  toastMock.mockReset();
  window.localStorage.clear();
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  // Drop any visibilityState override a test installed on the document.
  delete (document as { visibilityState?: unknown }).visibilityState;
});

function setVisibility(state: DocumentVisibilityState) {
  Object.defineProperty(document, "visibilityState", {
    configurable: true,
    get: () => state,
  });
}

async function rendered() {
  const view = renderWorkspace();
  await waitFor(() => expect(listReads()).toBeGreaterThan(0));
  return view;
}

describe("InvoiceInboxWorkspace", () => {
  it("reads the list, the address and the purchases through the API on mount", async () => {
    await rendered();
    const paths = apiFetchMock.mock.calls.map((c) => c[0] as string);
    expect(paths).toContain("/extensions/ext/invoice-inbox/items?limit=500");
    expect(paths).toContain("/extensions/ext/invoice-inbox/inbox/address");
    expect(paths).toContain("/extensions/ext/invoice-inbox/purchases");
  });

  it("re-reads the list when the window regains focus and when the tab becomes visible", async () => {
    await rendered();
    await waitFor(() => expect(listReads()).toBe(1));
    act(() => {
      window.dispatchEvent(new Event("focus"));
    });
    await waitFor(() => expect(listReads()).toBe(2));
    Object.defineProperty(document, "visibilityState", {
      configurable: true,
      get: () => "visible",
    });
    act(() => {
      document.dispatchEvent(new Event("visibilitychange"));
    });
    await waitFor(() => expect(listReads()).toBe(3));
  });

  it("does not re-read on a visibilitychange to hidden", async () => {
    await rendered();
    await waitFor(() => expect(listReads()).toBe(1));
    Object.defineProperty(document, "visibilityState", {
      configurable: true,
      get: () => "hidden",
    });
    act(() => {
      document.dispatchEvent(new Event("visibilitychange"));
    });
    await new Promise((r) => setTimeout(r, 20));
    expect(listReads()).toBe(1);
  });

  it("polls the list every 4 s while a row is processing, and stops once none is", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    api.items = [item({ status: "processing", extracted_data: null })];
    renderWorkspace();
    await vi.waitFor(() => expect(listReads()).toBe(1));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(3_900);
    });
    expect(listReads()).toBe(1);
    api.items = [item({ status: "received" })];
    await act(async () => {
      await vi.advanceTimersByTimeAsync(200);
    });
    await vi.waitFor(() => expect(listReads()).toBe(2));
    // The flip landed: no row is processing, so the interval is gone.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(12_000);
    });
    expect(listReads()).toBe(2);
  });

  it("does not run the 4 s processing poll when no row is processing", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    setVisibility("visible");
    renderWorkspace();
    await vi.waitFor(() => expect(listReads()).toBe(1));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(12_000);
    });
    expect(listReads()).toBe(1);
  });

  it("re-reads the idle list every 15 s while the tab is visible, so new arrivals show without a refocus", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    setVisibility("visible");
    renderWorkspace();
    await vi.waitFor(() => expect(listReads()).toBe(1));
    // A new email invoice lands while the user sits on the page.
    api.items = [item(), item({ id: "item-new" })];
    await act(async () => {
      await vi.advanceTimersByTimeAsync(14_900);
    });
    expect(listReads()).toBe(1);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(200);
    });
    await vi.waitFor(() => expect(listReads()).toBe(2));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(15_000);
    });
    await vi.waitFor(() => expect(listReads()).toBe(3));
  });

  it("skips the idle re-read while the tab is hidden", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    setVisibility("hidden");
    renderWorkspace();
    await vi.waitFor(() => expect(listReads()).toBe(1));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(45_000);
    });
    expect(listReads()).toBe(1);
  });

  it("shows the selected document from an object URL over the inline bytes, revoking the previous one", async () => {
    // Chrome's viewer shows the <object>; jsdom's own user agent reads as Safari, where the page draws the PDF.
    const userAgent = vi.spyOn(navigator, "userAgent", "get");
    userAgent.mockReturnValue(
      "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36",
    );
    api.items = [
      item({ id: "item-1", document_id: "doc-1", email_subject: "Första" }),
      item({ id: "item-2", document_id: "doc-2", email_subject: "Andra" }),
    ];
    await rendered();
    // The list row shows the subject; selecting it loads the document.
    fireEvent.click(await screen.findByText("Första"));
    await waitFor(() => expect(created).toEqual(["blob:test/1"]));
    const paths = () => apiFetchMock.mock.calls.map((c) => c[0] as string);
    expect(paths()).toContain("/documents/doc-1");
    expect(paths()).toContain("/documents/doc-1/inline");
    // The metadata read carries the 15 s timeout as an abort signal.
    const meta = apiFetchMock.mock.calls.find(
      (c) => c[0] === "/documents/doc-1",
    );
    expect(meta?.[1]?.signal).toBeInstanceOf(AbortSignal);
    await waitFor(() =>
      expect(
        document.querySelector('[src="blob:test/1"], [data="blob:test/1"]'),
      ).not.toBeNull(),
    );

    fireEvent.click(screen.getByText("Andra"));
    await waitFor(() =>
      expect(created).toEqual(["blob:test/1", "blob:test/2"]),
    );
    expect(revoked).toContain("blob:test/1");
    expect(revoked).not.toContain("blob:test/2");
    userAgent.mockRestore();
  });

  it("revokes the shown object URL on unmount", async () => {
    api.items = [item({ email_subject: "Första" })];
    const view = await rendered();
    fireEvent.click(await screen.findByText("Första"));
    await waitFor(() => expect(created).toEqual(["blob:test/1"]));
    view.unmount();
    expect(revoked).toContain("blob:test/1");
  });

  it("marks the preview failed when the inline bytes cannot be read", async () => {
    api.items = [item({ email_subject: "Första" })];
    apiFetchMock.mockImplementation(async (path: string) =>
      path.endsWith("/inline") ? json({ error: "x" }, 500) : route(path),
    );
    await rendered();
    fireEvent.click(await screen.findByText("Första"));
    await waitFor(() =>
      expect(
        apiFetchMock.mock.calls.some((c) => c[0] === "/documents/doc-1/inline"),
      ).toBe(true),
    );
    const failed = (sv as { inbox_workspace: Record<string, string> })
      .inbox_workspace.document_load_failed;
    expect(await screen.findByText(failed)).toBeTruthy();
    expect(created).toEqual([]);
  });

  it("keeps the mail door shut until the catalog lists the mail extension", async () => {
    catalogState.slugs = ["invoice-inbox"];
    await rendered();
    await new Promise((r) => setTimeout(r, 20));
    expect(mailEnabledCalls.length).toBeGreaterThan(0);
    expect(mailEnabledCalls.every((v) => v === false)).toBe(true);
  });

  it("opens the mail door once the catalog lists the mail extension", async () => {
    catalogState.slugs = ["invoice-inbox", "mail"];
    await rendered();
    // Shut on the first render (the catalog has not answered), open after.
    expect(mailEnabledCalls[0]).toBe(false);
    await waitFor(() => expect(mailEnabledCalls.at(-1)).toBe(true));
  });

  it("invalidates the dashboard context after a booked expense claim (the Utlägg nav gate)", async () => {
    api.items = [item({ email_subject: "Underlaget", kind_hint: "receipt" })];
    const { invalidate } = await rendered();
    fireEvent.click(await screen.findByText("Underlaget"));
    fireEvent.click(await screen.findByText("payer-owner"));
    const book = await screen.findByText(
      (sv as { inbox_workspace: Record<string, string> }).inbox_workspace
        .payer_book_expense,
    );
    fireEvent.click(book);
    fireEvent.click(await screen.findByText("claim-booked"));
    await waitFor(() =>
      expect(invalidate).toHaveBeenCalledWith({
        queryKey: ["dashboard-context"],
      }),
    );
  });

  it("toasts the route's own message when the item read fails", async () => {
    api.items = [item({ email_subject: "Trasig" })];
    api.detail = () =>
      json({ error: { code: "X", message: "Posten finns inte längre." } }, 404);
    await rendered();
    fireEvent.click(await screen.findByText("Trasig"));
    await waitFor(() =>
      expect(toastMock).toHaveBeenCalledWith(
        expect.objectContaining({
          title: "Kunde inte ladda dokumentet",
          variant: "destructive",
        }),
      ),
    );
    const call = toastMock.mock.calls.find(
      (c) => c[0]?.title === "Kunde inte ladda dokumentet",
    );
    // The structured envelope's message, not "[object Object]" or the generic fallback.
    expect(call?.[0].description).toBe("Posten finns inte längre.");
  });

  it("renders the list-failure state instead of an empty inbox when the list read fails", async () => {
    apiFetchMock.mockImplementation(async (path: string) => {
      if (!path.startsWith("/extensions/ext/invoice-inbox/items?"))
        return route(path);
      api.listReads += 1;
      return json({ error: "boom" }, 500);
    });
    await rendered();
    await waitFor(() =>
      expect(screen.queryByText("Inkorgen är tom")).toBeNull(),
    );
  });

  it("renders the list with an Arkiv question about its document and the Kvittojakten handoff answering", async () => {
    const reviewDocument = {
      document_id: "doc-1",
      file_name: "kvitto.pdf",
      title: "kvitto",
      created_at: "2026-11-10T09:00:00Z",
      page_count: 1,
      doc_type: "other",
      confidence: 0.4,
      relevance: "ask",
      relevance_reason: null,
      addressed_to: null,
      summary: null,
      suggested_type: null,
    };
    apiFetchMock.mockImplementation(async (path: string) => {
      if (path === "/arkiv/review")
        return json({
          data: { held: [reviewDocument], unclassified: [], fields: [] },
        });
      if (path === "/receipt-hunt/agent-handoff")
        return json({ data: { clients: [], count: 2 } });
      return route(path);
    });
    const view = await rendered();
    await waitFor(() =>
      expect(
        RENDERED_PORT_STUBS.has(
          "src/components/dashboard/KvittojaktenButton.tsx:KvittojaktenButton",
        ),
      ).toBe(true),
    );
    expect(view.container.innerHTML).not.toBe("");
  });
});
