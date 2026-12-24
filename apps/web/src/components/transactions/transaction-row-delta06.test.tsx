// @vitest-environment jsdom
import { TooltipProvider } from "@fortknox/ui/components/tooltip";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  configure,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import type { ComponentProps, ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { formatCurrency } from "@/lib/utils";
import sv from "@/messages/sv.json";
import type { BookingTemplateLibrary } from "@/types";
import { bankRowInitialLines } from "./bank-row-lines";
import TransactionBookingDialog from "./TransactionBookingDialog";
import { TransactionDrawer } from "./TransactionDrawer";
import TransactionStatusBar from "./TransactionStatusBar";
import type { TransactionWithInvoice } from "./transaction-types";

// banking.delta.06: Accounted only reads these components' source in tests. The cases pin what f55bc8614 changed: the
// drawer lists a Bankgirot split and hands its matches over, names what the bank's enrichment added, and tells the
// person's own choice from a recommendation; the booking dialog moves only a mall's bank line and keeps an attached
// document on the row; the page header has one filled primary and the bank's ways in behind a quiet menu.

const { apiFetch, role, form, push, sync } = vi.hoisted(() => ({
  apiFetch: vi.fn(),
  role: { canWrite: true },
  form: vi.fn(),
  push: vi.fn(),
  sync: { hasBankSync: true, connections: [{}] as object[], syncAll: vi.fn() },
}));
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
vi.mock("@/lib/hooks/use-can-write", () => ({ useCanWrite: () => role }));
vi.mock("@/lib/navigation/app-router", () => ({
  useAppRouter: () => ({ push }),
}));
vi.mock("@/components/transactions/BankSyncNowButton", () => ({
  useBankSync: () => ({ ...sync, lastSyncedAt: null, isBusy: false }),
}));
vi.mock("@/lib/reference-data/hooks", () => ({
  useCashAccounts: () => ({
    cashAccounts: [
      {
        id: "ca-1",
        ledger_account: "1931",
        currency: "SEK",
        name: "Sparkonto",
        enabled: true,
        is_primary: true,
      },
    ],
    isLoading: false,
  }),
}));
vi.mock("@/components/bookkeeping/JournalEntryForm", () => ({
  default: (props: { onBooked?: unknown }) => {
    form(props);
    return <div>formulär</div>;
  },
}));
vi.mock("@/components/bookkeeping/DocumentViewerPane", () => ({
  default: ({ documentId }: { documentId: string }) => (
    <div>visar {documentId}</div>
  ),
}));

const row = (over: object = {}) =>
  ({
    id: "tx-1",
    date: "2026-05-04",
    description: "Bankgiro insättning",
    amount: 1500,
    amount_sek: 1500,
    currency: "SEK",
    exchange_rate: null,
    cash_account_id: "ca-1",
    document_id: null,
    ...over,
  }) as unknown as TransactionWithInvoice;

const wrap = (ui: ReactNode) => (
  <QueryClientProvider
    client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
  >
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <TooltipProvider>{ui}</TooltipProvider>
    </IntlProvider>
  </QueryClientProvider>
);

const part = (seq: number, amount: number, invoice: object | null) => ({
  part_id: `p-${seq}`,
  seq,
  amount,
  currency: "SEK",
  counterparty_name: `Betalare ${seq}`,
  counterparty_org_number: "5560160680",
  counterparty_account: null,
  reference: "10017",
  invoice_numbers: [],
  message: null,
  suggestion_reason: null,
  suggested_invoice: invoice,
});
const invoice = (
  id: string,
  kind: "customer_invoice" | "supplier_invoice" = "customer_invoice",
) => ({
  kind,
  invoice_id: id,
  invoice_number: "1001",
  counterparty_name: "Kund AB",
  remaining_amount: 500,
  currency: "SEK",
});

configure({ asyncUtilTimeout: 5000 });

let parts: object[];

beforeEach(() => {
  role.canWrite = true;
  parts = [];
  sync.hasBankSync = true;
  Element.prototype.scrollIntoView = vi.fn();
  Element.prototype.hasPointerCapture = () => false;
  apiFetch.mockImplementation(async (path: string) =>
    path.endsWith("/parts")
      ? Response.json({ data: { parts, batch_suggestion: null } })
      : Response.json({ data: null }),
  );
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

const drawer = (over: Partial<ComponentProps<typeof TransactionDrawer>> = {}) =>
  render(
    wrap(
      <TransactionDrawer
        transaction={row()}
        accountLabel="Sparkonto"
        categoryLabel={null}
        primaryLabel="Bokför"
        onPrimary={vi.fn()}
        onOpenCategory={vi.fn()}
        actions={[]}
        methodLabel={null}
        originalName={null}
        isPreMigration={false}
        processing={false}
        onClose={vi.fn()}
        {...over}
      />,
    ),
  );

describe("TransactionDrawer", () => {
  it("lists the row's split and hands over every suggested invoice with its part's amount", async () => {
    parts = [
      part(1, 500, invoice("inv-1")),
      part(2, 700, null),
      part(3, 300, invoice("inv-3")),
    ];
    const onMatchParts = vi.fn();
    drawer({ onMatchParts });
    fireEvent.click(
      await screen.findByRole("button", { name: "Matcha 2 fakturor" }),
    );
    expect(apiFetch).toHaveBeenCalledWith("/transactions/tx-1/parts");
    expect(onMatchParts).toHaveBeenCalledWith([
      { kind: "customer_invoice", invoice_id: "inv-1", amount: 500 },
      { kind: "customer_invoice", invoice_id: "inv-3", amount: 300 },
    ]);
    expect(screen.getAllByText("556016-0680 · OCR 10017")).toHaveLength(3);
    expect(screen.getByText(sv.tx_parts.no_invoice)).toBeTruthy();
  });

  it("offers no batch for a split naming both kinds, nor on a row that cannot be split-matched", async () => {
    parts = [
      part(1, 500, invoice("inv-1")),
      part(2, 500, invoice("si-1", "supplier_invoice")),
    ];
    drawer({ onMatchParts: vi.fn() });
    await screen.findByText("Betalare 1");
    expect(screen.queryByRole("button", { name: /^Matcha/ })).toBeNull();
    cleanup();
    parts = [part(1, 500, invoice("inv-1"))];
    drawer();
    await screen.findByText("Betalare 1");
    expect(screen.queryByRole("button", { name: /^Matcha/ })).toBeNull();
  });

  it("shows the enrichment: org number, IBAN in fours, the original amount with its rate, both countries, the balance", () => {
    drawer({
      transaction: row({
        amount: -1100,
        exchange_rate: 11,
        counterparty_org_number: "5560160680",
        counterparty_iban: "DE89370400440532013000",
        instructed_amount: -100,
        instructed_currency: "EUR",
        billing_country: "DE",
        card_country: "FR",
        balance_after: 2500,
      }),
    });
    const text = document.body.textContent ?? "";
    for (const expected of [
      "556016-0680",
      "DE89 3704 0044 0532 0130 00",
      "kurs 11",
      "Tyskland (DE)",
      "Frankrike (FR)",
      formatCurrency(2500, "SEK"),
    ])
      expect(text).toContain(expected);
  });

  it("says a recommendation is one, and lets the person's own choice stand alone", () => {
    drawer({ categoryLabel: "Kontor", proposalWhy: "Vald av dig" });
    expect(screen.getByText("Vår rekommendation · Vald av dig")).toBeTruthy();
    cleanup();
    drawer({
      categoryLabel: "Kontor",
      proposalWhy: "Vald av dig",
      proposalOwn: true,
    });
    expect(screen.getByText("Vald av dig")).toBeTruthy();
  });
});

interface FormProps {
  initialLines: {
    account_number: string;
    debit_amount: string;
    credit_amount: string;
    line_description: string;
  }[];
  onDuplicateMatched: (journalEntryId: string) => void;
}
const formProps = () => (form.mock.lastCall ?? [])[0] as FormProps;
const lineList = () =>
  formProps().initialLines.map((l) => [
    l.account_number,
    l.debit_amount,
    l.credit_amount,
    l.line_description,
  ]);

const booking = (
  over: Partial<ComponentProps<typeof TransactionBookingDialog>> = {},
) =>
  render(
    wrap(
      <TransactionBookingDialog
        open
        onOpenChange={vi.fn()}
        transaction={row()}
        onBooked={vi.fn()}
        {...over}
      />,
    ),
  );

describe("TransactionBookingDialog", () => {
  it("books a mall as saved but for its bank line, whichever leg is tagged Betalning (crm#1321)", () => {
    booking({
      preselectedTemplate: {
        id: "mall-1",
        lines: [
          {
            account: "1930",
            label: "Bank",
            side: "debit",
            type: "business",
            ratio: 1,
          },
          {
            account: "1580",
            label: "Fordran",
            side: "credit",
            type: "settlement",
            ratio: 1,
          },
        ],
      } as unknown as BookingTemplateLibrary,
    });
    expect(lineList().map(([account, d, k]) => [account, d, k])).toEqual([
      ["1931", "1500.00", ""],
      ["1580", "", "1500.00"],
    ]);
  });

  it("opens a proposal with the review's words on every line and the bank's name on the bank line", () => {
    booking({
      proposalLineDescription: "Försäljning",
      proposalLines: [
        { side: "debet", account: "1930", amount: 1500, settlement: true },
        { side: "kredit", account: "3001", amount: 1200 },
        { side: "kredit", account: "2611", amount: 300 },
      ],
    });
    expect(lineList()).toEqual([
      ["1931", "1500.00", "", "Sparkonto"],
      ["3001", "", "1200.00", "Försäljning"],
      ["2611", "", "300.00", "Försäljning"],
    ]);
  });

  it("shows the row's own underlag, and reports a match as booked with no new pin when nothing was attached", async () => {
    const onBooked = vi.fn();
    apiFetch.mockImplementation(async (path: string) =>
      path === "/transactions/tx-1/underlag"
        ? Response.json({
            data: {
              source: "pinned",
              document: { id: "doc-1", file_name: "kvitto.pdf" },
            },
          })
        : Response.json({ data: { id: "doc-1" } }),
    );
    booking({ transaction: row({ document_id: "doc-1" }), onBooked });
    expect(await screen.findByText("visar doc-1")).toBeTruthy();
    formProps().onDuplicateMatched("je-1");
    // Nothing was attached here: the row keeps its pin and none is reported.
    await waitFor(() =>
      expect(onBooked).toHaveBeenCalledWith("tx-1", "je-1", null, true),
    );
  });
});

describe("bankRowInitialLines", () => {
  it("puts the foreign amount and rate on the bank leg only", () => {
    const [bank, counter] = bankRowInitialLines(
      { amount: -100, amount_sek: null, currency: "EUR", exchange_rate: 11.1 },
      "Valutakonto",
      "1932",
      "6540",
    );
    expect(bank).toMatchObject({
      account_number: "1932",
      debit_amount: "",
      credit_amount: "1110.00",
      currency: "EUR",
    });
    expect(counter).toEqual({
      account_number: "6540",
      debit_amount: "1110.00",
      credit_amount: "",
      line_description: "",
    });
  });
});

describe("TransactionStatusBar", () => {
  const open = async () => {
    const trigger = screen.getByRole("button", { name: "Banken" });
    fireEvent.pointerDown(trigger, { button: 0, ctrlKey: false });
    await screen.findByRole("menu");
  };

  it("keeps the bank's ways in behind Banken and Ny transaktion as the primary", async () => {
    const onCreate = vi.fn();
    render(wrap(<TransactionStatusBar onOpenCreateDialog={onCreate} />));
    fireEvent.click(screen.getByRole("button", { name: "Ny transaktion" }));
    expect(onCreate).toHaveBeenCalledOnce();
    await open();
    fireEvent.click(screen.getByRole("menuitem", { name: /Synka bank nu/ }));
    expect(sync.syncAll).toHaveBeenCalledOnce();
    await open();
    fireEvent.click(
      screen.getByRole("menuitem", { name: /Importera bankfil/ }),
    );
    expect(push).toHaveBeenCalledWith("/import?mode=bank");
  });

  it("hides the sync without bank sync and locks the primary for a read-only member", async () => {
    sync.hasBankSync = false;
    role.canWrite = false;
    render(wrap(<TransactionStatusBar onOpenCreateDialog={vi.fn()} />));
    expect(
      screen
        .getByRole("button", { name: "Ny transaktion" })
        .hasAttribute("disabled"),
    ).toBe(true);
    await open();
    expect(screen.queryByRole("menuitem", { name: /Synka/ })).toBeNull();
  });
});
