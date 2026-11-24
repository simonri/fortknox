// @vitest-environment jsdom
import { QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import InvoiceEditor, {
  type InvoiceForEdit,
} from "@/components/invoices/InvoiceEditor";
import { makeInvoice } from "@/lib/invoices/test-helpers";
import sv from "@/messages/sv.json";
import { makeQueryClient } from "@/providers/react-query";
import type { Customer } from "@/types";

/**
 * invoicing.web.04 (Accounted has no render test of the editor; its source-shape test is
 * entry-row-pointer-targets.test.ts): the editor mounts in its create and edit modes, and its two Fortknox-only reads
 * go to the routes that replace the supabase-js queries (GET /invoices/count, GET /invoices/deduction-history).
 */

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
  usePathname: () => "/invoices/new",
}));

const CUSTOMER = vi.hoisted(
  () =>
    ({
      id: "22222222-2222-4222-8222-222222222222",
      company_id: "11111111-1111-4111-8111-111111111111",
      name: "Kund AB",
      customer_type: "individual",
      country: "SE",
      email: "kund@example.se",
      default_payment_terms: 30,
    }) as unknown as Customer,
);

vi.mock("@/lib/reference-data/hooks", () => ({
  useCustomers: () => ({
    customers: [CUSTOMER],
    isLoading: false,
    error: null,
  }),
  useCompanySettings: () => ({
    settings: null,
    updateSettings: vi.fn(),
    refetch: vi.fn(),
  }),
  useFiscalPeriods: () => ({ periods: [] }),
  useArticles: () => ({ articles: [] }),
  useAccounts: () => ({ accounts: [] }),
  useCashAccounts: () => ({ cashAccounts: [] }),
  useDimensions: () => ({ dimensions: [] }),
}));
vi.mock("@tanstack/react-router", async (importOriginal) => {
  const actual =
    await importOriginal<typeof import("@tanstack/react-router")>();
  return {
    ...actual,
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
      entity_type: "aktiebolag",
    },
    role: "owner",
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
    useCapability: () => true,
  };
});

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status });
}

function requested(): string[] {
  return apiFetch.mock.calls.map((call) => String(call[0]));
}

function renderEditor(node: ReactNode) {
  return render(
    <QueryClientProvider client={makeQueryClient()}>
      <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
        {node}
      </IntlProvider>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  apiFetch.mockReset();
  apiFetch.mockImplementation(async (path: string) => {
    if (path === "/invoices/count") return json({ data: { count: 0 } });
    if (path.startsWith("/invoices/next-number"))
      return json({ data: { preview: "1001" } });
    if (path.startsWith("/invoices/deduction-history"))
      return json({ data: [] });
    if (path === "/cash-accounts/payee-defaults")
      return json({ data: { accounts: [], defaults: [] } });
    return json({ error: "not in this test" }, 500);
  });
  window.matchMedia ??= ((query: string) => ({
    matches: false,
    media: query,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  })) as unknown as typeof window.matchMedia;
  globalThis.ResizeObserver ??= class {
    observe() {}
    unobserve() {}
    disconnect() {}
  } as unknown as typeof ResizeObserver;
  Element.prototype.scrollIntoView ??= () => {};
});

afterEach(cleanup);

describe("InvoiceEditor", () => {
  it("mounts a new invoice and reads the company's invoice count through GET /invoices/count", async () => {
    renderEditor(<InvoiceEditor mode="create" />);

    expect(
      (await screen.findAllByText(sv.invoice_editor.title_invoice)).length,
    ).toBeGreaterThan(0);
    await waitFor(() => expect(requested()).toContain("/invoices/count"));
    expect(requested()).toContain(
      "/invoices/next-number?document_type=invoice",
    );
    expect(
      requested().some((path) =>
        path.startsWith("/invoices/deduction-history"),
      ),
    ).toBe(false);
  });

  it("opens a new offert when the list asked for one", async () => {
    renderEditor(<InvoiceEditor mode="create" initialDocumentType="quote" />);
    expect(
      (await screen.findAllByText(sv.invoice_editor.title_quote)).length,
    ).toBeGreaterThan(0);
  });

  it("reads the customer's issued deduction invoices for a draft with a customer", async () => {
    const draft = {
      ...makeInvoice({
        status: "draft",
        invoice_number: null,
        customer_id: CUSTOMER.id,
        invoice_date: "2026-05-01",
        due_date: "2026-05-31",
      }),
      items: [],
    } as unknown as InvoiceForEdit;

    renderEditor(<InvoiceEditor mode="edit" initial={draft} />);

    await waitFor(() =>
      expect(requested()).toContain(
        `/invoices/deduction-history?customer_id=${CUSTOMER.id}`,
      ),
    );
  });
});
