// @vitest-environment jsdom
import { TooltipProvider } from "@fortknox/ui/components/tooltip-provider";
import { QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import type { ReactNode } from "react";
import { Suspense } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, describe, expect, it, vi } from "vitest";
import sv from "@/messages/sv.json";
import { makeQueryClient } from "@/providers/react-query";
import { Route as DetailRoute } from "@/routes/_app/supplier-invoices/$id";
import { Route as ListRoute } from "@/routes/_app/supplier-invoices/index";
import { Route as PaymentFilesRoute } from "@/routes/_app/supplier-invoices/payment-files";

/**
 * purchasing.web.02 (Accounted has no test rendering these pages): the supplier-invoice list, detail and betalfil
 * history pages mount against the API reads that replaced their fetch('/api/...') calls and show what those reads
 * return.
 */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({
  apiFetch,
  apiFetcher: (input: RequestInfo | URL) => apiFetch(String(input)),
}));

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
  };
});
vi.mock("@/components/auth/HrefLink", () => ({
  Link: ({ href, children }: { href: string; children: ReactNode }) => (
    <a href={href}>{children}</a>
  ),
}));
vi.mock("@/lib/navigation/use-search-params", () => ({
  useSearchParams: () => new URLSearchParams(),
  usePathname: () => "/supplier-invoices",
}));
const push = vi.hoisted(() => vi.fn());
vi.mock("@/lib/navigation/app-router", () => ({
  useAppRouter: () => ({ push, replace: vi.fn(), refresh: vi.fn() }),
}));
vi.mock("@/components/common/DetailPager", () => ({
  DetailPager: () => null,
}));
// EmptyState's action is a router Link; these mounts have no router.
vi.mock("@/components/ui/empty-state", () => ({
  EmptyState: ({ title }: { title: string }) => <p>{title}</p>,
}));

const INVOICE = {
  id: "si-1",
  supplier_id: "sup-1",
  supplier: { id: "sup-1", name: "Derome AB", org_number: "556000-0001" },
  supplier_invoice_number: "4711",
  arrival_number: 12,
  invoice_date: "2026-03-01",
  due_date: "2026-03-31",
  created_at: "2026-03-02T08:00:00Z",
  status: "registered",
  approved_at: null,
  paid_at: null,
  bank_entered_at: null,
  is_credit_note: false,
  reverse_charge: false,
  currency: "SEK",
  subtotal: 1000,
  vat_amount: 250,
  total: 1250,
  paid_amount: 0,
  remaining_amount: 1250,
  ore_rounding: null,
  payment_reference: null,
  document_id: null,
  registration_journal_entry_id: "je-1",
  payment_journal_entry_id: null,
  notes: null,
  items: [
    {
      id: "item-1",
      description: "Virke",
      quantity: 1,
      unit: "st",
      unit_price: 1000,
      account_number: "4010",
      vat_rate: 0.25,
      line_total: 1000,
      vat_amount: 250,
      accrual_period_start: null,
      accrual_period_end: null,
      accrual_balance_account: null,
    },
  ],
  payments: [],
};

const BATCH = {
  id: "b1b2b3b4-0000-4000-8000-000000000001",
  created_at: "2026-03-10T09:00:00Z",
  item_count: 2,
  total_amount: 3000,
  status: "created",
  settled_count: 1,
};

function respond(path: string): { status: number; body: unknown } {
  if (path === "/supplier-invoices?status=all")
    return { status: 200, body: { data: [INVOICE] } };
  if (path === "/supplier-invoices/payment-batches?status=created")
    return {
      status: 200,
      body: { data: [{ supplier_invoice_ids: [INVOICE.id] }] },
    };
  if (path === "/supplier-invoices/payment-batches?status=all")
    return { status: 200, body: { data: [BATCH] } };
  if (path === `/supplier-invoices/${INVOICE.id}`)
    return { status: 200, body: { data: INVOICE } };
  if (path === `/supplier-invoices/lifecycle?ids=${INVOICE.id}`)
    return {
      status: 200,
      body: {
        data: {
          stages: {
            [INVOICE.id]: {
              stage: "registered",
              approved_at: null,
              batch: null,
              paid: null,
              reconciled_through: null,
            },
          },
        },
      },
    };
  if (path === "/settings")
    return { status: 200, body: { data: { accounting_method: "accrual" } } };
  return { status: 200, body: { data: [] } };
}

function serve() {
  apiFetch.mockImplementation(async (path: string) => {
    const { status, body } = respond(path);
    return new Response(JSON.stringify(body), { status });
  });
}

function mount(Page: React.ComponentType) {
  render(
    <QueryClientProvider client={makeQueryClient()}>
      <IntlProvider
        locale="sv"
        messages={sv}
        onError={() => {}}
        timeZone="Europe/Stockholm"
      >
        <TooltipProvider>
          <Suspense>
            <Page />
          </Suspense>
        </TooltipProvider>
      </IntlProvider>
    </QueryClientProvider>,
  );
}

afterEach(() => {
  cleanup();
  apiFetch.mockReset();
  push.mockReset();
  vi.restoreAllMocks();
});

describe("/supplier-invoices", () => {
  it("lists the invoices GET /supplier-invoices?status=all returns, with the I betalfil chip", async () => {
    serve();
    const Page = ListRoute.options.component;
    expect(Page).toBeDefined();
    if (!Page) return;
    await Page.preload?.();
    mount(Page);

    expect(await screen.findByText("Derome AB")).toBeTruthy();
    expect(screen.getByText("4711")).toBeTruthy();
    expect(
      await screen.findByText(sv.supplier_invoices.in_batch_chip),
    ).toBeTruthy();
    // A registered, unattested row offers attest on an accrual company.
    expect(await screen.findByText(sv.supplier_invoices.approve)).toBeTruthy();
  });

  it("opens the invoice when a row is clicked", async () => {
    serve();
    const Page = ListRoute.options.component;
    if (!Page) return;
    await Page.preload?.();
    mount(Page);
    fireEvent.click(await screen.findByText("Derome AB"));
    expect(push).toHaveBeenCalledWith(`/supplier-invoices/${INVOICE.id}`);
  });

  it("shows the empty state when there are no invoices", async () => {
    apiFetch.mockImplementation(
      async () => new Response(JSON.stringify({ data: [] }), { status: 200 }),
    );
    const Page = ListRoute.options.component;
    if (!Page) return;
    await Page.preload?.();
    mount(Page);
    expect(
      await screen.findByText(sv.supplier_invoices.empty_title),
    ).toBeTruthy();
  });
});

describe("/supplier-invoices/$id", () => {
  it("renders the invoice GET /supplier-invoices/{id} returns, and its lifecycle strip", async () => {
    serve();
    vi.spyOn(DetailRoute, "useParams").mockReturnValue({
      id: INVOICE.id,
    } as never);
    const Page = DetailRoute.options.component;
    expect(Page).toBeDefined();
    if (!Page) return;
    await Page.preload?.();
    mount(Page);

    expect(await screen.findByText("Leverantörsfaktura 4711")).toBeTruthy();
    expect(screen.getAllByText("Virke").length).toBe(2);
    await waitFor(() =>
      expect(apiFetch.mock.calls.map(([p]) => String(p))).toContain(
        `/supplier-invoices/lifecycle?ids=${INVOICE.id}`,
      ),
    );
    expect(
      await screen.findByText(
        sv.supplier_invoice_detail.strip_registered.replace(
          "{date}",
          "2026-03-02",
        ),
      ),
    ).toBeTruthy();
    expect(
      screen.getAllByText(sv.supplier_invoice_detail.approve).length,
    ).toBeGreaterThan(0);
  });

  it("shows not-found when the read fails", async () => {
    apiFetch.mockImplementation(
      async () =>
        new Response(
          JSON.stringify({ error: { code: "NOT_FOUND", message: "x" } }),
          {
            status: 404,
          },
        ),
    );
    vi.spyOn(DetailRoute, "useParams").mockReturnValue({
      id: "missing",
    } as never);
    const Page = DetailRoute.options.component;
    if (!Page) return;
    await Page.preload?.();
    mount(Page);
    expect(
      await screen.findByText(sv.supplier_invoice_detail.not_found),
    ).toBeTruthy();
  });
});

describe("/supplier-invoices/payment-files", () => {
  it("lists the batches GET /supplier-invoices/payment-batches?status=all returns", async () => {
    serve();
    const Page = PaymentFilesRoute.options.component;
    expect(Page).toBeDefined();
    if (!Page) return;
    await Page.preload?.();
    mount(Page);

    expect(
      await screen.findByText(
        sv.supplier_payment_files.settled_count
          .replace("{settled}", "1")
          .replace("{total}", "2"),
      ),
    ).toBeTruthy();
    expect(apiFetch.mock.calls.map(([p]) => String(p))).toContain(
      "/supplier-invoices/payment-batches?status=all",
    );
  });

  it("shows the empty state when there are no batches", async () => {
    apiFetch.mockImplementation(
      async () => new Response(JSON.stringify({ data: [] }), { status: 200 }),
    );
    const Page = PaymentFilesRoute.options.component;
    if (!Page) return;
    await Page.preload?.();
    mount(Page);
    expect(
      await screen.findByText(sv.supplier_payment_files.empty_title),
    ).toBeTruthy();
  });
});
