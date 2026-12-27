// @vitest-environment jsdom
import { QueryClientProvider } from "@tanstack/react-query";
import { createRouter } from "@tanstack/react-router";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { type ReactNode, Suspense } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { InvoiceEditorShellSkeleton } from "@/components/invoices/editor/InvoiceEditorShellSkeleton";
import sv from "@/messages/sv.json";
import { makeQueryClient } from "@/providers/react-query";
import { Route as CreditRoute } from "@/routes/_app/invoices/$id/credit";
import { Route as EditRoute } from "@/routes/_app/invoices/$id/edit";
import { Route as DetailRoute } from "@/routes/_app/invoices/$id/index";
import { Route as NewRoute } from "@/routes/_app/invoices/new";
import { routeTree } from "@/routeTree.gen";

/**
 * invoicing.web.01 and delta.01 (no Accounted test renders these pages): the four routes exist with their loading.tsx as the
 * pendingComponent, the detail page renders an invoice read through GET /invoices/{id} and its sibling reads, says in
 * place what it could not load and cancels a quote through its route, the edit page says in place what it could not load and refuses an invoice that
 * is no longer an editable draft, and a read-only member gets the invoice instead of the edit and credit pages.
 */

const INVOICE_ID = "33333333-3333-4333-8333-333333333333";

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));

const router = vi.hoisted(() => ({
  push: vi.fn(),
  replace: vi.fn(),
  refresh: vi.fn(),
}));
vi.mock("@/lib/navigation/app-router", () => ({ useAppRouter: () => router }));
vi.mock("@/lib/navigation/use-search-params", () => ({
  useSearchParams: () => new URLSearchParams(),
  usePathname: () => `/invoices/${INVOICE_ID}`,
}));
// The detail page mounts the (closed) mark-paid dialog, ported by invoicing.web.05, which reads the chart and the
// cash accounts.
const EMPTY_LIST = vi.hoisted((): never[] => []);
vi.mock("@/lib/reference-data/hooks", () => ({
  useCompanySettings: () => ({ settings: null }),
  useAccounts: () => ({ accounts: EMPTY_LIST, isLoading: false, error: null }),
  useCashAccounts: () => ({ cashAccounts: EMPTY_LIST, isLoading: false }),
  usePaymentBankLedger: () => "1930",
  // SendInvoiceDialog (invoicing.web.06), mounted closed on the detail page.
  useFiscalPeriods: () => ({
    periods: EMPTY_LIST,
    isLoading: false,
    error: null,
  }),
}));
vi.mock("@/components/common/DetailPager", () => ({ DetailPager: () => null }));
vi.mock("@/components/auth/HrefLink", () => ({
  Link: ({ href, children }: { href: string; children: ReactNode }) => (
    <a href={href}>{children}</a>
  ),
}));
vi.mock("@/components/invoices/InvoiceEditor", () => ({
  default: ({ initial }: { initial: { invoice_number: string } }) => (
    <p>editor {initial.invoice_number}</p>
  ),
}));
vi.mock("@/components/invoices/editor/CreditNoteEditor", () => ({
  CreditNoteEditor: ({ invoiceId }: { invoiceId: string }) => (
    <p>credit note of {invoiceId}</p>
  ),
}));
const member = vi.hoisted(() => ({ role: "owner" }));
vi.mock("@tanstack/react-router", async (importOriginal) => {
  const actual =
    await importOriginal<typeof import("@tanstack/react-router")>();
  return {
    ...actual,
    useRouter: () => ({ history: { replace: router.replace } }),
    Link: ({ to, children }: { to: string; children: ReactNode }) => (
      <a href={to}>{children}</a>
    ),
  };
});
vi.mock("@/contexts/CompanyContext", async (importOriginal) => {
  const actual =
    await importOriginal<typeof import("@/contexts/CompanyContext")>();
  const value = {
    company: {
      id: "11111111-1111-4111-8111-111111111111",
      name: "Testbolaget AB",
    },
    get role() {
      return member.role;
    },
    companies: [],
    isTeamMember: false,
    team: null,
    isSandbox: false,
    capabilities: [],
  };
  return {
    ...actual,
    useCompany: () => value,
    useCompanyOptional: () => value,
  };
});

function invoiceRow(overrides: Record<string, unknown> = {}) {
  return {
    id: INVOICE_ID,
    invoice_number: "F1001",
    invoice_date: "2026-05-01",
    due_date: "2026-05-31",
    status: "sent",
    document_type: "invoice",
    currency: "SEK",
    subtotal: 1000,
    vat_amount: 250,
    total: 1250,
    vat_treatment: "standard_25",
    credited_invoice_id: null,
    converted_from_id: null,
    journal_entry_id: null,
    paid_at: null,
    paid_amount: 0,
    remaining_amount: 1250,
    your_reference: null,
    our_reference: null,
    notes: null,
    reverse_charge_text: null,
    created_at: "2026-05-01T08:00:00Z",
    customer: {
      id: "44444444-4444-4444-8444-444444444444",
      name: "Kund AB",
      customer_type: "swedish_business",
      email: "kund@example.se",
    },
    items: [
      {
        id: "i2",
        sort_order: 2,
        description: "Andra raden",
        quantity: 1,
        unit: "st",
        unit_price: 400,
        line_total: 400,
        vat_rate: 25,
      },
      {
        id: "i1",
        sort_order: 1,
        description: "Konsulttimmar",
        quantity: 6,
        unit: "tim",
        unit_price: 100,
        line_total: 600,
        vat_rate: 25,
      },
    ],
    ...overrides,
  };
}

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status });
}

function respondWith(
  invoice: unknown,
  invoiceStatus = 200,
  {
    related = {},
    reads = {},
  }: {
    related?: Record<string, unknown>;
    reads?: Record<string, unknown[]>;
  } = {},
) {
  apiFetch.mockImplementation(async (path: string) => {
    if (path === `/invoices/${INVOICE_ID}`)
      return json(
        invoiceStatus === 200
          ? { data: invoice }
          : { error: { code: "INVOICE_NOT_FOUND" } },
        invoiceStatus,
      );
    if (path.endsWith("/related"))
      return json({
        data: {
          credit_note: null,
          undone_credit_note: null,
          original_invoice: null,
          converted_from: null,
          quote_invoices: [],
          quote_order: null,
          registration_voucher: null,
          ...related,
        },
      });
    if (path.endsWith("/peppol/deliveries"))
      return json({ data: [], transport: { available: false }, access: null });
    // No collections on the invoice: the page shows nothing about them.
    if (path === `/invoices/${INVOICE_ID}/collection`) return json(null, 404);
    for (const [suffix, rows] of Object.entries(reads))
      if (path.endsWith(suffix)) return json({ data: rows });
    return json({ data: [] });
  });
}

async function renderRoute(
  Route: typeof DetailRoute | typeof EditRoute | typeof CreditRoute,
) {
  vi.spyOn(Route, "useParams").mockReturnValue({ id: INVOICE_ID } as never);
  const Page = Route.options.component;
  if (!Page) throw new Error("no component");
  await Page.preload?.();
  return render(
    <QueryClientProvider client={makeQueryClient()}>
      <IntlProvider
        locale="sv"
        messages={sv}
        onError={() => {}}
        timeZone="Europe/Stockholm"
      >
        <Suspense>
          <Page />
        </Suspense>
      </IntlProvider>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  member.role = "owner";
  router.push.mockReset();
  router.replace.mockReset();
});

afterEach(() => {
  cleanup();
  apiFetch.mockReset();
  vi.restoreAllMocks();
});

describe("invoice routes", () => {
  it("are routed, each with its loading.tsx as the pendingComponent", () => {
    const paths = Object.keys(createRouter({ routeTree }).routesByPath);
    expect(paths).toEqual(
      expect.arrayContaining([
        "/invoices/$id",
        "/invoices/$id/edit",
        "/invoices/$id/credit",
        "/invoices/new",
      ]),
    );
    expect(EditRoute.options.pendingComponent).toBe(InvoiceEditorShellSkeleton);
    expect(CreditRoute.options.pendingComponent).toBe(
      InvoiceEditorShellSkeleton,
    );
    expect(NewRoute.options.pendingComponent).toBe(InvoiceEditorShellSkeleton);
    expect(DetailRoute.options.pendingComponent).toBeDefined();
  });
});

describe("/invoices/$id", () => {
  it("renders the invoice read through the API, lines in display order", async () => {
    respondWith(invoiceRow());
    await renderRoute(DetailRoute);

    expect(
      await screen.findByRole("heading", { name: "Faktura F1001" }),
    ).toBeTruthy();
    expect(screen.getAllByText("Kund AB").length).toBeGreaterThan(0);
    const lines = screen
      .getAllByText(/Konsulttimmar|Andra raden/)
      .map((el) => el.textContent);
    expect(lines.indexOf("Konsulttimmar")).toBeLessThan(
      lines.indexOf("Andra raden"),
    );
    const called = apiFetch.mock.calls.map(([p]) => String(p));
    for (const suffix of [
      "",
      "/reminders",
      "/payments",
      "/rot-rut-payout-items",
      "/payment-vouchers",
      "/deliveries",
    ]) {
      expect(called).toContain(`/invoices/${INVOICE_ID}${suffix}`);
    }
    await waitFor(() =>
      expect(
        called.concat(apiFetch.mock.calls.map(([p]) => String(p))),
      ).toContain(`/invoices/${INVOICE_ID}/related`),
    );
  });

  it("says in the page that no invoice has this id, with the way back to the list", async () => {
    respondWith(null, 404);
    await renderRoute(DetailRoute);
    expect(await screen.findByText("Fakturan hittades inte")).toBeTruthy();
    expect(
      screen
        .getByRole("link", { name: "Tillbaka till listan" })
        .getAttribute("href"),
    ).toBe("/invoices");
    expect(screen.queryByRole("button", { name: "Försök igen" })).toBeNull();
    expect(router.push).not.toHaveBeenCalled();
  });

  it("says in the page that the read failed, and Försök igen reads again", async () => {
    respondWith(null, 500);
    await renderRoute(DetailRoute);
    expect((await screen.findByRole("alert")).textContent).toContain(
      "Kunde inte ladda faktura",
    );
    expect(router.push).not.toHaveBeenCalled();

    respondWith(invoiceRow());
    fireEvent.click(screen.getByRole("button", { name: "Försök igen" }));
    expect(
      await screen.findByRole("heading", { name: "Faktura F1001" }),
    ).toBeTruthy();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("links the credit note whose credit was undone, marked Ångrad", async () => {
    respondWith(invoiceRow(), 200, {
      related: {
        undone_credit_note: {
          id: "k1",
          invoice_number: "K1",
          status: "cancelled",
        },
      },
    });
    await renderRoute(DetailRoute);
    const link = await screen.findByRole("link", { name: "K1" });
    expect(link.getAttribute("href")).toBe("/invoices/k1");
    expect(link.parentElement?.textContent).toContain("Ångrad");
  });

  it("leads an invoice registered from the books to its verifikat", async () => {
    respondWith(
      invoiceRow({ items: [], status: "paid", journal_entry_id: "je-1" }),
      200,
      {
        related: {
          registration_voucher: { voucher_series: "A", voucher_number: 12 },
        },
      },
    );
    await renderRoute(DetailRoute);
    const note = await screen.findByText(/registrerad från tidigare bokföring/);
    await waitFor(() => expect(note.textContent).toContain("verifikat A12"));
  });

  it("shows what a quote invoiced in parts has invoiced so far, oldest part first", async () => {
    respondWith(
      invoiceRow({ document_type: "quote", invoice_number: "7" }),
      200,
      {
        related: {
          quote_invoices: [
            { id: "p2", invoice_number: "F3", status: "draft", subtotal: 100 },
            { id: "p1", invoice_number: "F2", status: "sent", subtotal: 300 },
          ],
        },
      },
    );
    await renderRoute(DetailRoute);
    const first = await screen.findByRole("link", { name: "Faktura F2" });
    expect(
      first.closest("span.tabular-nums")?.textContent?.replace(/\s/g, " "),
    ).toMatch(/^400 kr av 1 000 kr exkl\. moms: Faktura F2, Faktura F3$/);
  });

  it("shows the customer's own words on a reminder", async () => {
    respondWith(invoiceRow({ status: "overdue" }), 200, {
      reads: {
        "/reminders": [
          {
            id: "r1",
            reminder_level: 1,
            sent_at: "2026-06-15T08:00:00Z",
            email_to: "kund@example.se",
            response_type: "disputed",
            response_note: "Fel antal timmar",
          },
        ],
      },
    });
    await renderRoute(DetailRoute);
    expect(
      await screen.findByText("Kunden skrev: \u201dFel antal timmar\u201d"),
    ).toBeTruthy();
  });

  it("makulerar a quote through its route and returns to Offerter", async () => {
    respondWith(invoiceRow({ document_type: "quote", invoice_number: "7" }));
    await renderRoute(DetailRoute);
    const [menu] = await screen.findAllByRole("button", {
      name: "Fler alternativ",
    });
    fireEvent.keyDown(menu, { key: "Enter" });
    fireEvent.click(await screen.findByRole("menuitem", { name: "Makulera" }));
    await waitFor(() => expect(router.push).toHaveBeenCalledWith("/quotes"));
    expect(apiFetch).toHaveBeenCalledWith(`/invoices/${INVOICE_ID}/cancel`, {
      method: "POST",
    });
  });
});

describe("/invoices/$id/edit", () => {
  it("hands an editable draft to the editor", async () => {
    respondWith(invoiceRow({ status: "draft", invoice_number: "F1002" }));
    await renderRoute(EditRoute);
    expect(await screen.findByText("editor F1002")).toBeTruthy();
    expect(router.replace).not.toHaveBeenCalled();
  });

  it("sends a sent invoice back to its detail page", async () => {
    respondWith(invoiceRow());
    await renderRoute(EditRoute);
    await waitFor(() =>
      expect(router.replace).toHaveBeenCalledWith(`/invoices/${INVOICE_ID}`),
    );
    expect(screen.queryByText(/^editor/)).toBeNull();
  });

  it("says in the page that no invoice has this id, with the way back to the list", async () => {
    respondWith(null, 404);
    await renderRoute(EditRoute);
    expect(await screen.findByText("Fakturan hittades inte")).toBeTruthy();
    expect(
      screen
        .getByRole("link", { name: "Tillbaka till listan" })
        .getAttribute("href"),
    ).toBe("/invoices");
    expect(screen.queryByRole("button", { name: "Försök igen" })).toBeNull();
    expect(router.replace).not.toHaveBeenCalled();
  });

  it("says in the page that the read failed, and Försök igen reads again", async () => {
    respondWith(null, 500);
    await renderRoute(EditRoute);
    expect((await screen.findByRole("alert")).textContent).toContain(
      "Kunde inte ladda faktura",
    );
    expect(router.replace).not.toHaveBeenCalled();

    respondWith(invoiceRow({ status: "draft", invoice_number: "F1002" }));
    fireEvent.click(screen.getByRole("button", { name: "Försök igen" }));
    expect(await screen.findByText("editor F1002")).toBeTruthy();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("sends a read-only member to the invoice, never its edit form", async () => {
    member.role = "viewer";
    respondWith(invoiceRow({ status: "draft" }));
    const { container } = await renderRoute(EditRoute);
    await waitFor(() =>
      expect(router.replace).toHaveBeenCalledWith(`/invoices/${INVOICE_ID}`),
    );
    await waitFor(() => expect(apiFetch).toHaveBeenCalled());
    expect(container.textContent).toBe("");
  });
});

describe("/invoices/$id/credit", () => {
  it("opens the credit note editor on the invoice", async () => {
    await renderRoute(CreditRoute);
    expect(
      await screen.findByText(`credit note of ${INVOICE_ID}`),
    ).toBeTruthy();
    expect(router.replace).not.toHaveBeenCalled();
  });

  it("sends a read-only member to the invoice, never the credit note editor", async () => {
    member.role = "viewer";
    const { container } = await renderRoute(CreditRoute);
    await waitFor(() =>
      expect(router.replace).toHaveBeenCalledWith(`/invoices/${INVOICE_ID}`),
    );
    expect(container.textContent).toBe("");
  });
});
