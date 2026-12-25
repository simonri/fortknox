// @vitest-environment jsdom
import { TooltipProvider } from "@fortknox/ui/components/tooltip";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { IntlProvider } from "use-intl";
import {
  afterEach,
  beforeAll,
  beforeEach,
  describe,
  expect,
  it,
  vi,
} from "vitest";
import { bankNetAccountTest } from "@/lib/bookkeeping/bank-leg";
import type { BookedDuplicateCandidate } from "@/lib/transactions/booking-duplicate-detection";
import sv from "@/messages/sv.json";
import BulkBookDialog from "./BulkBookDialog";
import DuplicateBookingDialog from "./DuplicateBookingDialog";
import ExpenseClaimPickerDialog from "./ExpenseClaimPickerDialog";
import type { TransactionWithInvoice } from "./transaction-types";

// banking.delta.04: Accounted renders none of these dialogs in a test. The cases pin what f55bc8614 changed: the bank
// side is measured on the rows' own ledgers, a filed momsperiod asks once and the retry carries every answer given, a
// refusal is said in the footer, a covering samlingsverifikat and the skattekonto's own booking get their own dialog,
// and unread expense claims are never "no open claims".

const { toast, apiFetch, templates, cashAccounts } = vi.hoisted(() => ({
  toast: vi.fn(),
  apiFetch: vi.fn(),
  templates: vi.fn(),
  cashAccounts: vi.fn(),
}));
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast }),
}));
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
vi.mock("@/lib/reference-data/hooks", () => ({
  useAccounts: () => ({ accounts: [], isLoading: false }),
  useBookingTemplates: () => ({ templates: templates(), isLoading: false }),
  useCashAccounts: () => ({ cashAccounts: cashAccounts(), isLoading: false }),
  useCompanySettings: () => ({ settings: null }),
}));
vi.mock("@/components/dimensions/LineDimensionFields", () => ({
  default: () => null,
}));

beforeAll(() => {
  Element.prototype.scrollIntoView = vi.fn();
  Element.prototype.hasPointerCapture = () => false;
});
beforeEach(() => {
  templates.mockReturnValue([
    RENT,
    { ...RENT, id: "tpl-2", name: "Dold", is_hidden: true },
  ]);
  cashAccounts.mockReturnValue([]);
});
afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

const RENT = {
  id: "tpl-1",
  name: "Hyra",
  description: null,
  is_system: false,
  is_hidden: false,
  lines: [
    {
      account: "5010",
      side: "debit",
      type: "business",
      ratio: 1,
      label: "Lokalhyra",
    },
    {
      account: "1930",
      side: "credit",
      type: "settlement",
      ratio: 1,
      label: "Bank",
    },
  ],
};

const row = (over: Partial<TransactionWithInvoice> = {}) =>
  ({
    id: "tx-1",
    date: "2026-03-02",
    amount: -100,
    currency: "SEK",
    description: "Kontoret",
    cash_account_id: null,
    document_id: null,
    ...over,
  }) as TransactionWithInvoice;

const json = (status: number, body: unknown) =>
  new Response(JSON.stringify(body), { status });

function wrap(ui: React.ReactNode) {
  return render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <TooltipProvider>{ui}</TooltipProvider>
    </IntlProvider>,
  );
}

const M = sv.tx_bulk_book;
const D = sv.transactions;

function openBulk(rows = [row(), row({ id: "tx-2", amount: -50.25 })]) {
  const props = { onOpenChange: vi.fn(), onSuccess: vi.fn() };
  wrap(<BulkBookDialog open transactions={rows} {...props} />);
  return props;
}
const confirm = () =>
  screen.getByRole("button", { name: M.confirm }) as HTMLButtonElement;
const sent = () =>
  apiFetch.mock.calls.map(([path, init]) => [path, JSON.parse(init.body)]);

describe("BulkBookDialog", () => {
  it("offers the company's visible templates and says in the footer what it books", () => {
    openBulk();
    expect(screen.getAllByRole("radio").map((r) => r.textContent)).toEqual([
      "Hyra",
    ]);
    expect(confirm().disabled).toBe(true);
    fireEvent.click(screen.getByRole("radio"));
    expect(confirm().disabled).toBe(false);
    expect(document.body.textContent).toContain("150,25");
    expect(screen.getByText(M.balance_ok)).toBeTruthy();
    expect(screen.getByText(M.bank_ok)).toBeTruthy();
  });

  it("asks about a filed momsperiod and sends the batch again with both answers", async () => {
    const props = openBulk();
    const candidate = { ...SIBLING };
    apiFetch
      .mockResolvedValueOnce(
        json(409, {
          error: {
            code: "TRANSACTION_BOOK_POSSIBLE_DUPLICATE",
            details: { candidate },
          },
        }),
      )
      .mockResolvedValueOnce(
        json(409, {
          error: {
            code: "BULK_BOOK_VAT_PERIOD_FILED",
            details: {
              warnings: [
                {
                  code: "VAT_PERIOD_FILED",
                  details: {},
                  message_sv: "Momsen för mars är lämnad.",
                  message_en: "Filed.",
                },
              ],
            },
          },
        }),
      )
      .mockResolvedValueOnce(
        json(200, { data: { voucher_series: "A", voucher_number: 220 } }),
      );
    fireEvent.click(screen.getByRole("radio"));
    fireEvent.click(confirm());
    fireEvent.click(
      await screen.findByRole("button", {
        name: D.dialog_duplicate_book_anyway,
      }),
    );
    await screen.findByText("Momsen för mars är lämnad.");
    expect(props.onSuccess).not.toHaveBeenCalled();
    fireEvent.click(
      screen.getByRole("button", { name: sv.voucherWarnings.confirm }),
    );
    await waitFor(() => expect(props.onSuccess).toHaveBeenCalledTimes(1));

    const base = {
      tx_ids: ["tx-1", "tx-2"],
      template_id: "tpl-1",
      mode: "one_line_per_tx",
      entry_description: expect.stringContaining("2026-03-02"),
    };
    expect(sent()).toEqual([
      ["/transactions/bulk-book", base],
      ["/transactions/bulk-book", { ...base, force: true }],
      [
        "/transactions/bulk-book",
        { ...base, force: true, confirm_filed_vat_period: true },
      ],
    ]);
    expect(props.onOpenChange).toHaveBeenCalledWith(false);
  });

  it("keeps a refusal in the footer with the dialog open", async () => {
    const props = openBulk();
    apiFetch.mockResolvedValue(
      json(400, {
        error: {
          code: "X",
          message: "Perioden är låst.",
          message_en: "Locked.",
        },
      }),
    );
    fireEvent.click(screen.getByRole("radio"));
    fireEvent.click(confirm());
    expect(await screen.findByText("Perioden är låst.")).toBeTruthy();
    expect(props.onOpenChange).not.toHaveBeenCalled();
  });

  it("measures the bank side on a cash account outside 19xx", () => {
    cashAccounts.mockReturnValue([
      {
        id: "ca-stripe",
        ledger_account: "1686",
        currency: "SEK",
        is_primary: false,
      },
    ]);
    openBulk([row({ cash_account_id: "ca-stripe" })]);
    fireEvent.click(screen.getByRole("tab", { name: M.tab_manual }));
    const accounts = screen.getAllByRole("textbox", {
      name: M.col_account,
    }) as HTMLInputElement[];
    const debits = screen.getAllByRole("textbox", { name: M.col_debit });
    expect(accounts.map((a) => a.value)).toEqual(["1686", ""]);
    // Money out of the Stripe balance to the bank: 1930 is the other end.
    fireEvent.change(accounts[1], { target: { value: "1930" } });
    fireEvent.change(debits[1], { target: { value: "100,00" } });
    expect(screen.getByText(M.bank_ok)).toBeTruthy();
    expect(confirm().disabled).toBe(false);
    fireEvent.change(debits[1], { target: { value: "99,99" } });
    expect(confirm().disabled).toBe(true);
  });
});

describe("bankNetAccountTest", () => {
  it("counts all of 19xx for a cash ledger, and only its own ledger otherwise", () => {
    const cash = bankNetAccountTest(["1930"]);
    expect([cash("1930"), cash("1940"), cash("193"), cash("1686")]).toEqual([
      true,
      true,
      false,
      false,
    ]);
    const stripe = bankNetAccountTest(["1686"]);
    expect([stripe("1686"), stripe("1930")]).toEqual([true, false]);
  });
});

const SIBLING: BookedDuplicateCandidate = {
  transaction_id: "tx-9",
  journal_entry_id: "je-9",
  voucher_label: "A142",
  entry_date: "2026-03-02",
  description: "Kontoret",
  amount: -100,
  account_number: null,
  currency: null,
  amount_in_currency: null,
  amount_verified: true,
  unverified_reason: null,
};

function openDuplicate(candidate: BookedDuplicateCandidate, subject?: string) {
  const props = {
    onCancel: vi.fn(),
    onBookAnyway: vi.fn(),
    onMatched: vi.fn(),
    onIgnored: vi.fn(),
  };
  wrap(
    <DuplicateBookingDialog
      candidate={candidate}
      processing={false}
      subject={subject}
      matchTransaction={{ id: "tx-1", currency: "SEK" }}
      {...props}
    />,
  );
  return props;
}

describe("DuplicateBookingDialog", () => {
  it("names what is being booked, and offers to ignore a row a samlingsverifikat already holds", () => {
    openDuplicate(
      {
        ...SIBLING,
        transaction_id: null,
        account_number: "1930",
        covering: { booked: 500, held: 100, unlinked: 400 },
      },
      "Kontoret, 100 kr",
    );
    expect(screen.getByText("Kontoret, 100 kr")).toBeTruthy();
    expect(document.body.textContent).toMatch(
      /samlingsverifikat .* och 400\skr av det/,
    );
    expect(
      screen.getByRole("button", { name: D.dialog_duplicate_ignore }),
    ).toBeTruthy();
  });

  it("does not offer to ignore another ledger-only voucher", () => {
    openDuplicate({
      ...SIBLING,
      transaction_id: null,
      account_number: "1930",
    });
    expect(
      screen.queryByRole("button", { name: D.dialog_duplicate_ignore }),
    ).toBeNull();
    expect(
      screen.getByRole("button", { name: D.dialog_duplicate_match }),
    ).toBeTruthy();
  });

  it("offers only cancel and book anyway when the skattekonto already booked the tax", () => {
    const props = openDuplicate({
      ...SIBLING,
      transaction_id: null,
      amount: 1234,
      skattekonto: { tax_account: "2710", skattekonto_account: "1630" },
    } as BookedDuplicateCandidate);
    expect(document.body.textContent).toContain("2710");
    expect(
      screen.queryByRole("button", { name: D.dialog_duplicate_match }),
    ).toBeNull();
    fireEvent.click(
      screen.getByRole("button", { name: D.dialog_duplicate_book_anyway }),
    );
    expect(props.onBookAnyway).toHaveBeenCalledTimes(1);
  });
});

describe("ExpenseClaimPickerDialog", () => {
  const claim = (id: string, over = {}) => ({
    id,
    employee_id: "emp-1",
    claimant_name: "Anna Berg",
    liability_account: "2890",
    amount_sek: 50,
    expense_date: "2026-03-01",
    description: `Kvitto ${id}`,
    ...over,
  });
  const open = () =>
    wrap(
      <ExpenseClaimPickerDialog
        open
        onOpenChange={vi.fn()}
        transaction={row()}
        onMatched={vi.fn()}
      />,
    );

  it("says a failed read as one, and reads again on Försök igen", async () => {
    apiFetch
      .mockResolvedValueOnce(json(500, {}))
      .mockResolvedValueOnce(json(200, { data: [claim("a")] }));
    open();
    const retry = await screen.findByRole("button", { name: /Försök igen/ });
    expect(screen.queryByText(sv.tx_expense_claim_picker.no_claims)).toBeNull();
    fireEvent.click(retry);
    expect(await screen.findByText(/Kvitto a/)).toBeTruthy();
  });

  it("leaves out a claim repaid with a salary, keeping one the API says nothing about", async () => {
    apiFetch.mockResolvedValue(
      json(200, {
        data: [
          claim("a", { awaits_payout: true }),
          claim("b", { awaits_payout: false }),
          claim("c"),
          claim("d", { awaits_payout: true, liability_account: "2018" }),
        ],
      }),
    );
    open();
    await screen.findByText(/Kvitto a/);
    expect(screen.queryByText(/Kvitto b/)).toBeNull();
    expect(screen.getByText(/Kvitto c/)).toBeTruthy();
    expect(screen.queryByText(/Kvitto d/)).toBeNull();
  });
});
