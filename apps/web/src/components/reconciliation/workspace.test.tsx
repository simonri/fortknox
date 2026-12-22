// @vitest-environment jsdom
/**
 * ReconciliationWorkspace, SignoffDialog, ReconciliationPairs and MatchVerifikationPicker against a mocked API:
 * Accounted has no component test for them. These pin what reconciliation.delta.01 brought to the pin.
 */

import { TooltipProvider } from "@fortknox/ui/components/tooltip";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type {
  ReconciliationAccount,
  ReconciliationItem,
} from "@/lib/reconciliation/schemas";
import { formatCurrency } from "@/lib/utils";
import sv from "@/messages/sv.json";

const mocks = vi.hoisted(() => ({
  apiFetch: vi.fn(),
  replace: vi.fn(),
  push: vi.fn(),
  search: "account=bank:c1",
  scope: vi.fn(),
  bookingScreen: false,
}));

vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch: mocks.apiFetch }));
vi.mock("@/lib/navigation/app-router", () => {
  const router = { replace: mocks.replace, push: mocks.push };
  return { useAppRouter: () => router };
});
vi.mock("@/lib/navigation/use-search-params", () => ({
  useSearchParams: () => new URLSearchParams(mocks.search),
  usePathname: () => "/reconciliation",
}));
vi.mock("@/components/providers/FiscalScopeProvider", () => ({
  useFiscalScope: mocks.scope,
}));
vi.mock("@/contexts/CompanyContext", async (original) => ({
  ...(await original<typeof import("@/contexts/CompanyContext")>()),
  useBookingScreenEnabled: () => mocks.bookingScreen,
  useCompany: () => ({ company: { id: "co1" }, role: "owner" }),
}));
vi.mock("@tanstack/react-router", async (original) => ({
  ...(await original<typeof import("@tanstack/react-router")>()),
  Link: (props: { children?: React.ReactNode }) => (
    <span>{props.children}</span>
  ),
}));
vi.mock("@/components/auth/HrefLink", () => ({
  Link: (props: React.AnchorHTMLAttributes<HTMLAnchorElement>) => (
    <a {...props}>{props.children}</a>
  ),
}));
vi.mock("@fortknox/ui/components/page-header", () => ({
  PageHeader: (props: { action?: React.ReactNode }) => (
    <header>{props.action}</header>
  ),
}));
vi.mock("./AccountOverview", () => ({
  AccountOverview: (props: { account: ReconciliationAccount }) => (
    <div>flow {props.account.account_key}</div>
  ),
}));

import {
  MatchVerifikationPicker,
  type UnlinkedGLLine,
} from "./MatchVerifikationPicker";
import { PairRow } from "./ReconciliationPairs";
import { ReconciliationWorkspace } from "./ReconciliationWorkspace";
import { SignoffDialog, type SignoffPreviewResult } from "./SignoffDialog";

const t = sv.reconciliation;
const PERIOD = {
  id: "p1",
  period_start: "2026-01-01",
  period_end: "2026-12-31",
};

const ACCOUNT: ReconciliationAccount = {
  account_key: "bank:c1",
  kind: "bank",
  account_number: "1930",
  name: "Konto",
  currency: "SEK",
  logo_url: null,
  source: { type: "psd2", synced_at: null, stale: false },
  status: null,
  superseded_by: null,
};

const accountsAnswer = (accounts: ReconciliationAccount[]) =>
  new Response(JSON.stringify({ data: { accounts } }), { status: 200 });

const show = (ui: React.ReactNode) =>
  render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <TooltipProvider>{ui}</TooltipProvider>
    </IntlProvider>,
  );

beforeEach(() => {
  for (const mock of [mocks.apiFetch, mocks.replace, mocks.push, mocks.scope])
    mock.mockReset();
  mocks.search = "account=bank:c1";
  mocks.bookingScreen = false;
  mocks.scope.mockReturnValue({ periodId: "p1", period: PERIOD, ready: true });
});
afterEach(cleanup);

describe("ReconciliationWorkspace", () => {
  it("opens the account in the URL, reads without status, and closes to Konton", async () => {
    mocks.apiFetch.mockImplementation(async () => accountsAnswer([ACCOUNT]));
    show(<ReconciliationWorkspace />);
    expect(await screen.findByText("flow bank:c1")).toBeTruthy();
    expect(mocks.apiFetch.mock.calls[0][0]).toContain("with_status=false");
    fireEvent.click(screen.getByRole("button", { name: t.v2_close }));
    expect(mocks.push).toHaveBeenCalledWith("/accounts");
    expect(mocks.replace).not.toHaveBeenCalled();
  });

  it("goes back to Konton when the list does not hold the account", async () => {
    mocks.search = "account=bank:gone";
    mocks.apiFetch.mockImplementation(async () => accountsAnswer([ACCOUNT]));
    show(<ReconciliationWorkspace />);
    await waitFor(() =>
      expect(mocks.replace).toHaveBeenCalledWith("/accounts"),
    );
  });

  it("says the first load failed and retries it", async () => {
    mocks.apiFetch.mockRejectedValue(new Error("offline"));
    show(<ReconciliationWorkspace />);
    expect(await screen.findByText(t.load_failed_title)).toBeTruthy();
    mocks.apiFetch.mockImplementation(async () => accountsAnswer([ACCOUNT]));
    fireEvent.click(screen.getByRole("button", { name: sv.common.retry }));
    expect(await screen.findByText("flow bank:c1")).toBeTruthy();
  });

  it("reads nothing without a started fiscal year", () => {
    mocks.scope.mockReturnValue({ periodId: null, period: null, ready: true });
    show(<ReconciliationWorkspace />);
    expect(mocks.apiFetch).not.toHaveBeenCalled();
    expect(
      screen.getByText(sv.empty.preset_no_started_year_title),
    ).toBeTruthy();
  });
});

describe("SignoffDialog", () => {
  const open = (
    preview: SignoffPreviewResult,
    over: Partial<React.ComponentProps<typeof SignoffDialog>> = {},
  ) => {
    const onSubmit = vi.fn(async () => null);
    show(
      <SignoffDialog
        open
        onOpenChange={vi.fn()}
        accountName="Konto"
        accountNumber="1930"
        defaultDate="2026-01-31"
        maxDate="2026-01-31"
        unexplained={0}
        currency="SEK"
        onPreview={async () => preview}
        onSubmit={onSubmit}
        {...over}
      />,
    );
    return onSubmit;
  };

  it("shows the bank's balance against the books with the parts of the difference", async () => {
    open({
      kind: "ok",
      unexplained: 0,
      bank: {
        warning: "BANK_BALANCE_DIFFERS",
        balance: {
          as_of: "2026-01-31",
          bank_balance: 900,
          booked_balance: 1000,
          difference: -100,
          unbooked: { count: 2, total: -70 },
          before_history: null,
          rest: -30,
        } as never,
      },
    });
    expect(await screen.findByText(t.signoff_bank_balance_hint)).toBeTruthy();
    const text = document.body.textContent ?? "";
    expect(text).toContain(formatCurrency(-70, "SEK"));
    expect(text).toContain(formatCurrency(-30, "SEK"));
  });

  it("holds the statement's balance against the booked balance the preview reads", async () => {
    const onSubmit = open(
      {
        kind: "ok",
        unexplained: 0,
        bank: {
          warning: "NO_BANK_BALANCE",
          balance: {
            as_of: "2026-01-31",
            bank_balance: null,
            booked_balance: 1000,
            difference: null,
            unbooked: null,
            before_history: null,
            rest: null,
          } as never,
        },
      },
      { askStatementBalance: true },
    );
    expect(await screen.findByText(t.signoff_bank_balance_hint)).toBeTruthy();
    const input = screen.getByLabelText(t.signoff_statement_balance);
    const submit = screen.getByRole("button", {
      name: t.signoff_confirm,
    }) as HTMLButtonElement;

    fireEvent.change(input, { target: { value: "tolv" } });
    expect(screen.getByRole("alert").textContent).toBe(
      t.signoff_balance_unreadable,
    );
    expect(submit.disabled).toBe(true);

    fireEvent.change(input, { target: { value: "1 000,00" } });
    expect(screen.queryByText(t.signoff_bank_balance_hint)).toBeNull();
    expect(submit.disabled).toBe(false);
    fireEvent.click(submit);
    await waitFor(() =>
      expect(onSubmit).toHaveBeenCalledWith(
        expect.objectContaining({ external_balance: 1000 }),
      ),
    );
  });
});

describe("PairRow", () => {
  const row = (
    item: Partial<ReconciliationItem>,
    over: Partial<React.ComponentProps<typeof PairRow>> = {},
  ) =>
    show(
      <table>
        <tbody>
          <PairRow
            item={{
              item_id: "tx1",
              item_type: "transaction",
              side: "external",
              bucket: "unmatched_external",
              date: "2026-03-01",
              description: "Rad",
              amount: -100,
              currency: "SEK",
              actions: ["book"],
              ...item,
            }}
            isSkv={false}
            sourceLabel="Bank"
            currency="SEK"
            busy={false}
            anyBusy={false}
            onMatch={vi.fn()}
            onUnmatch={vi.fn()}
            onIgnore={vi.fn()}
            onUnignore={vi.fn()}
            onBook={vi.fn()}
            moveTargets={[]}
            onMove={vi.fn()}
            {...over}
          />
        </tbody>
      </table>,
    );

  it("books a bank row in Bankrader, or on the booking screen where it is on", () => {
    row({});
    expect(
      screen.getByRole("link", { name: t.row_book }).getAttribute("href"),
    ).toBe("/transactions?highlight=tx1");
    cleanup();
    mocks.bookingScreen = true;
    row({});
    expect(
      screen.getByRole("link", { name: t.row_book }).getAttribute("href"),
    ).toBe("/bokfor?transaktion=tx1");
  });

  it("offers Matcha on a skattekonto row a verifikat already covers, not Bokför", () => {
    const onLinkInstead = vi.fn();
    row(
      { item_type: "skattekonto_transaction", covered_by_ledger: true },
      { isSkv: true, onLinkInstead },
    );
    expect(screen.getAllByText(t.chip_covered).length).toBeGreaterThan(0);
    expect(screen.queryByRole("button", { name: t.row_book })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: t.row_match }));
    expect(onLinkInstead).toHaveBeenCalled();
  });

  it("states a verifikat row in its own currency", () => {
    row(
      {
        item_type: "journal_entry",
        side: "ledger",
        bucket: "unmatched_ledger",
        actions: ["review"],
      },
      { currency: "EUR" },
    );
    expect(document.body.textContent).toContain("kr");
    expect(document.body.textContent).not.toContain("€");
    expect(
      screen.getByRole("link", { name: t.row_review }).getAttribute("href"),
    ).toBe("/bookkeeping/tx1");
  });
});

describe("MatchVerifikationPicker", () => {
  it("lists the candidates at once and removes a picked one by its chip", () => {
    const line = (id: string, n: number) =>
      ({
        line_id: `l${id}`,
        journal_entry_id: id,
        voucher_series: "A",
        voucher_number: n,
        entry_date: "2026-03-01",
        entry_description: `Verifikat ${id}`,
        line_description: null,
        debit_amount: 100,
        credit_amount: 0,
        currency: "SEK",
      }) as unknown as UnlinkedGLLine;
    const onToggle = vi.fn();
    show(
      <MatchVerifikationPicker
        glLines={[line("e1", 1), line("e2", 2)]}
        selectedIds={["e1"]}
        onToggle={onToggle}
      />,
    );
    fireEvent.click(screen.getByText("Verifikat e2"));
    expect(onToggle).toHaveBeenLastCalledWith("e2");
    fireEvent.click(screen.getAllByRole("button")[0]);
    expect(onToggle).toHaveBeenLastCalledWith("e1");
  });
});
