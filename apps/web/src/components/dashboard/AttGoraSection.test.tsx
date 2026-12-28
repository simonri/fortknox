// @vitest-environment jsdom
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
import { formatCurrency } from "@/lib/utils";
import {
  type SupplierInvoiceAttestDue,
  WORKLIST_CATEGORIES,
  type WorklistCategory,
  type WorklistCounts,
} from "@/lib/worklist/types";
import sv from "@/messages/sv.json";
import AttGoraSection from "./AttGoraSection";

const mocks = vi.hoisted(() => ({
  apiFetch: vi.fn(),
  refresh: vi.fn(),
  toast: vi.fn(),
}));
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch: mocks.apiFetch }));
vi.mock("@/lib/navigation/app-router", () => {
  const router = { push: vi.fn(), replace: vi.fn(), refresh: mocks.refresh };
  return { useAppRouter: () => router };
});
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast: mocks.toast }),
}));
vi.mock("@/components/auth/HrefLink", () => ({
  Link: ({
    href,
    children,
    onClick,
  }: {
    href: string;
    children: ReactNode;
    onClick?: () => void;
  }) => (
    <a href={href} onClick={onClick}>
      {children}
    </a>
  ),
}));
vi.mock("@tanstack/react-router", async (original) => ({
  ...(await original<object>()),
  Link: ({ to, children }: { to: string; children: ReactNode }) => (
    <a href={to}>{children}</a>
  ),
}));
vi.mock("./KopplingarChips", () => ({ KopplingarChips: () => null }));
vi.mock("@/components/bookkeeping/DocumentViewerPane", () => ({
  default: ({ documentId }: { documentId: string }) => (
    <div>file {documentId}</div>
  ),
}));
vi.mock("@/components/payments/PayeeChangeDialog", () => ({
  PayeeChangeDialog: ({ onDecided }: { onDecided: () => void }) => (
    <button type="button" onClick={onDecided}>
      decide
    </button>
  ),
}));

const TODAY = "2026-05-10";

function worklist(
  over: Partial<Record<WorklistCategory, number>> = {},
  more: Partial<WorklistCounts> = {},
): WorklistCounts {
  const counts = Object.fromEntries(
    WORKLIST_CATEGORIES.map((c) => [c, 0]),
  ) as Record<WorklistCategory, number>;
  return { counts: { ...counts, ...over }, total: 0, ...more };
}

const attest: SupplierInvoiceAttestDue = {
  supplier_invoice_id: "si-1",
  supplier_name: "Kontorsbolaget",
  supplier_invoice_number: "F-77",
  arrival_number: 7,
  total: 1250.5,
  currency: "SEK",
  due_date: "2026-05-11",
};

function show(
  props: Partial<Parameters<typeof AttGoraSection>[0]> = {},
  role = "owner",
) {
  const company = { id: "c1", name: "Alfa AB" };
  const value: CompanyContextValue = {
    company,
    role,
    companies: [{ company, role }],
    isTeamMember: false,
    team: null,
    isSandbox: false,
    capabilities: [],
    assistantAvailable: true,
    trialEndsAt: null,
    entitlementState: "paid",
    trialExpiredAt: null,
  };
  return render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <CompanyProvider value={value}>
        <AttGoraSection worklist={worklist()} todayIso={TODAY} {...props} />
      </CompanyProvider>
    </IntlProvider>,
  );
}

const hrefs = () =>
  screen.getAllByRole("link").map((link) => link.getAttribute("href"));
const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });
/** Answers by path; what is not named is a counts read or a 404. */
function serve(routes: Record<string, () => Response>) {
  mocks.apiFetch.mockImplementation(async (path: string) =>
    path in routes ? routes[path]() : json({}, 404),
  );
}

beforeEach(() => {
  serve({});
  vi.spyOn(console, "error").mockImplementation(() => {});
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.restoreAllMocks();
  window.history.replaceState(null, "", "/");
});

describe("AttGoraSection on Hem", () => {
  it("lists what waits: rows with a name, a date and an amount, each to its page", () => {
    show({
      worklist: worklist({ verifikat_missing_document: 3 }),
      attestsDue: [attest],
      attestedToPay: { count: 5, overdue: 2, next_due: "2026-05-01" } as never,
      skattekontoPayment: {
        due: "2026-05-12",
        charge: 900,
        balance: 0,
        amount: 900,
        count: 1,
        ocr: null,
        bankgiro: "5050-1055",
      },
    });
    expect(hrefs()).toEqual(
      expect.arrayContaining([
        "/supplier-invoices/si-1",
        "/supplier-invoices?tab=to_pay",
        "/skattekonto?betala=1",
      ]),
    );
    expect(screen.getByText(/^Attestera Kontorsbolaget/)).toBeTruthy();
    // Things, not rows: 1 due tomorrow and 2 overdue brådskar; the other 3 to
    // pay, the skattekonto charge and the underlag errand (one thing) wait.
    expect(
      screen.getByRole("heading", {
        level: 2,
        name: "3 saker brådskar. 5 till väntar.",
      }),
    ).toBeTruthy();
  });

  it.each([
    [{}, sv.dashboard.att_gora_empty_body],
    [{ emptyLedger: true }, sv.dashboard.att_gora_new_body],
  ])("an empty list (%j) says why it is empty", (props, body) => {
    show(props);
    expect(screen.getByText(body)).toBeTruthy();
  });

  it("without a bank feed it offers both ways to a first row, never all done", () => {
    show({ noBankFeed: true });
    expect(hrefs()).toContain("/import?mode=bank");
    expect(screen.queryByText(sv.hem.headline_clear)).toBeNull();
  });

  it("never says all done while a count could not be read", () => {
    show({ worklist: worklist({}, { incomplete: true }) });
    expect(screen.getByText(sv.hem.headline_incomplete)).toBeTruthy();
    fireEvent.click(screen.getByText(sv.common.retry));
    expect(mocks.refresh).toHaveBeenCalled();
  });

  it("drops a payee change once it is decided, and takes the counts the server answers", async () => {
    serve({
      "/worklist/counts": () =>
        json({ data: worklist({ supplier_invoice_approval: 4 }) }),
    });
    show({
      supplierPayeeChanges: [
        {
          supplier_invoice_id: "si-9",
          supplier_id: "s-9",
          supplier_name: "Bytaren AB",
          supplier_invoice_number: "B-1",
          arrival_number: 9,
          due_date: "2026-06-01",
          alert: "changed",
          decision: null,
          hold: "payee_unconfirmed",
          old_payee: "BG 1",
          new_payee: "BG 2",
        },
      ],
    });
    expect(hrefs()).toContain("/supplier-invoices/si-9");
    fireEvent.click(screen.getByText(sv.dashboard.supplier_payee_review));
    fireEvent.click(await screen.findByText("decide"));
    await waitFor(() =>
      expect(hrefs()).not.toContain("/supplier-invoices/si-9"),
    );
    expect(
      await screen.findByRole("heading", { level: 2, name: "4 saker väntar." }),
    ).toBeTruthy();
  });

  it("takes a new render's numbers instead of keeping the first ones", () => {
    const view = show({ attestsDue: [attest] });
    expect(hrefs()).toContain("/supplier-invoices/si-1");
    view.unmount();
    const first = worklist();
    const tree = (list: WorklistCounts, due: SupplierInvoiceAttestDue[]) => (
      <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
        <CompanyProvider
          value={{ company: null, role: "owner", companies: [] } as never}
        >
          <AttGoraSection worklist={list} todayIso={TODAY} attestsDue={due} />
        </CompanyProvider>
      </IntlProvider>
    );
    const { rerender } = render(tree(first, [attest]));
    rerender(tree(worklist(), []));
    expect(hrefs()).not.toContain("/supplier-invoices/si-1");
  });
});

describe("AttGoraSection in Börja", () => {
  const routes = {
    "/supplier-invoices/si-1": () =>
      json({
        data: {
          document_id: "doc-1",
          currency: "SEK",
          items: [
            {
              id: "b",
              description: "Andra",
              account_number: "6110",
              line_total: 250.5,
              sort_order: 2,
            },
            {
              id: "a",
              description: "Första",
              account_number: "5410",
              line_total: 1000,
              sort_order: 1,
            },
          ],
        },
      }),
  };
  const attestButton = () =>
    screen.getAllByRole("button", {
      name: sv.supplier_invoice_detail.approve,
    })[0];
  async function confirm() {
    fireEvent.click(attestButton());
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(
      within(dialog).getByRole("button", {
        name: sv.supplier_invoice_detail.approve,
      }),
    );
    return dialog;
  }

  it("shows the invoice's own file and its lines in their order", async () => {
    serve(routes);
    show({ view: "borja", attestsDue: [attest] });
    expect(await screen.findByText("file doc-1")).toBeTruthy();
    const text = document.body.textContent ?? "";
    expect(text.indexOf("Första")).toBeGreaterThan(-1);
    expect(text.indexOf("Första")).toBeLessThan(text.indexOf("Andra"));
    expect(text).toContain(formatCurrency(1000));
  });

  it("says when the underlag could not be read, and reads it again", async () => {
    show({ view: "borja", attestsDue: [attest] });
    await screen.findByText(sv.hem.step_underlag_failed, { exact: false });
    serve(routes);
    fireEvent.click(screen.getByText(sv.common.retry));
    expect(await screen.findByText("file doc-1")).toBeTruthy();
  });

  it("attests behind a confirmation, then drops the step and refreshes", async () => {
    serve({
      ...routes,
      "/supplier-invoices/si-1/approve": () =>
        json({ data: { attest: { approved: true, remaining: [] } } }),
    });
    show({ view: "borja", attestsDue: [attest] });
    await confirm();
    await waitFor(() =>
      expect(mocks.toast).toHaveBeenCalledWith({
        title: sv.supplier_invoice_detail.approved_title,
        description: sv.supplier_invoice_detail.approved_description,
      }),
    );
    expect(mocks.apiFetch).toHaveBeenCalledWith(
      "/supplier-invoices/si-1/approve",
      { method: "POST" },
    );
    expect(mocks.refresh).toHaveBeenCalled();
    expect(screen.queryByText("file doc-1")).toBeNull();
  });

  it("keeps the step and says why when the attest is refused", async () => {
    serve({
      ...routes,
      "/supplier-invoices/si-1/approve": () =>
        json({ error: { code: "X", message: "Redan betald." } }, 409),
    });
    show({ view: "borja", attestsDue: [attest] });
    const dialog = await confirm();
    expect((await within(dialog).findByRole("alert")).textContent).toBe(
      "Redan betald.",
    );
    expect(mocks.toast).not.toHaveBeenCalled();
    expect(mocks.refresh).not.toHaveBeenCalled();
  });

  it("walks the company's invoices to attest one at a time, soonest due first, without the person's own twice", async () => {
    const open = (id: string, due: string) => ({
      id,
      status: "registered",
      due_date: due,
      total: 100,
      remaining_amount: 100,
      supplier: { name: `Lev ${id}` },
      supplier_invoice_number: id,
      arrival_number: 1,
      currency: "SEK",
    });
    serve({
      ...routes,
      "/supplier-invoices?status=unsettled": () =>
        json({
          data: [
            open("si-3", "2026-06-20"),
            open("si-2", "2026-06-10"),
            open("si-1", "2026-05-11"),
          ],
        }),
    });
    show({
      view: "borja",
      attestsDue: [attest],
      worklist: worklist({ supplier_invoice_approval: 3 }),
    });
    fireEvent.click(await screen.findByRole("button", { name: /Lev si-2/ }));
    expect(new URL(window.location.href).searchParams.get("steg")).toBe(
      "attest-si-2",
    );
    expect(screen.getAllByRole("button", { name: /Lev si-/ })).toHaveLength(2);
  });
});
