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
import sv from "@/messages/sv.json";
import InvoiceMatchDialog, {
  type MatchAlreadyBooked,
} from "./InvoiceMatchDialog";
import type { TransactionWithInvoice } from "./transaction-types";

// banking.delta.04: Accounted only reads this dialog's source in tests. The cases pin what f55bc8614 changed: an excess
// or a provider's fee is booked only on the account the user named and with the amount shown, a booked row offers the
// storno instead of the confirm, the supplier match asks the duplicate check in its own reading, edited rows survive
// Klart, and the footer says what the match does.

const { apiFetch } = vi.hoisted(() => ({ apiFetch: vi.fn() }));
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
vi.mock("@/lib/reference-data/hooks", () => ({
  useAccounts: () => ({ accounts: [], isLoading: false }),
}));
vi.mock("@/lib/hooks/use-bas-catalog", () => ({
  useBasCatalog: () => ({ catalog: [] }),
}));

const m = sv.tx_invoice_match;
const BANK_ROWS = [
  {
    account_number: "1930",
    debit_amount: 1250,
    credit_amount: 0,
    description: "Inbetalning",
  },
  {
    account_number: "1510",
    debit_amount: 0,
    credit_amount: 1250,
    description: "Kundfordran",
  },
];
const PREVIEW = {
  entry_type: "clearing",
  lines: BANK_ROWS,
  invoice_already_booked: true,
  accounting_method: "accrual",
  is_fully_paid: true,
};

let preview: (url: URL) => object;
let candidate: object | null;

beforeAll(() => {
  Element.prototype.scrollIntoView = vi.fn();
  Element.prototype.hasPointerCapture = () => false;
});
beforeEach(() => {
  preview = () => PREVIEW;
  candidate = null;
  apiFetch.mockImplementation(async (path: string) => {
    const url = new URL(path, "http://api");
    return Response.json(
      url.pathname.endsWith("/preview") ? preview(url) : { candidate },
    );
  });
});
afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

function customerRow(amount: number, remaining = 1250) {
  return {
    id: "tx-1",
    date: "2026-05-04",
    description: "STRIPE PAYOUT",
    amount,
    currency: "SEK",
    potential_invoice: {
      id: "inv-1",
      invoice_number: "1001",
      status: "sent",
      currency: "SEK",
      total: remaining,
      remaining_amount: remaining,
      due_date: "2026-05-30",
      exchange_rate: null,
      customer: { name: "Kund AB" },
    },
  } as unknown as TransactionWithInvoice;
}

function supplierRow(amount: number, status = "registered") {
  return {
    id: "tx-2",
    date: "2026-05-04",
    description: "BG 123-4567",
    amount,
    currency: "SEK",
    potential_supplier_invoice: {
      id: "si-1",
      supplier_invoice_number: "F-77",
      arrival_number: 12,
      status,
      currency: "SEK",
      total: 1250,
      remaining_amount: 1250,
      due_date: "2026-05-30",
    },
  } as unknown as TransactionWithInvoice;
}

function show(
  transaction: TransactionWithInvoice,
  props: {
    alreadyBooked?: MatchAlreadyBooked;
    onSplitAcrossInvoices?: () => void;
  } = {},
) {
  const onConfirm = vi.fn();
  render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <TooltipProvider>
        <InvoiceMatchDialog
          open
          onOpenChange={vi.fn()}
          transaction={transaction}
          isConfirming={false}
          onConfirm={onConfirm}
          onLinkToExisting={vi.fn()}
          {...props}
        />
      </TooltipProvider>
    </IntlProvider>,
  );
  return onConfirm;
}

const confirm = () =>
  screen.getByRole<HTMLButtonElement>("button", { name: m.confirm_match });

describe("InvoiceMatchDialog at f55bc8614", () => {
  it("books an excess only on the account the user picked, with the excess shown", async () => {
    preview = (url) => {
      const account = url.searchParams.get("overpayment_account");
      return {
        ...PREVIEW,
        lines: account ? BANK_ROWS : [],
        overpayment: { excess: 250, accounts: ["3740", "2420"], account },
      };
    };
    const onSplitAcrossInvoices = vi.fn();
    const onConfirm = show(customerRow(1500), { onSplitAcrossInvoices });

    await screen.findByText(m.customer_overpayment_choose_first);
    expect(confirm().disabled).toBe(true);
    expect(screen.queryByText(m.booking_edit)).toBeNull();
    fireEvent.click(screen.getByText(m.split_across_invoices));
    expect(onSplitAcrossInvoices).toHaveBeenCalledOnce();

    fireEvent.click(
      screen.getByRole("radio", { name: m.customer_overpayment_account_2420 }),
    );
    await waitFor(() => expect(confirm().disabled).toBe(false));
    expect(screen.getByText(m.consequence_paid)).toBeTruthy();
    fireEvent.click(confirm());
    expect(onConfirm).toHaveBeenCalledWith({
      overpayment_account: "2420",
      overpayment_amount: 250,
    });
  });

  it("books a payout short of the invoice as a partial until the user names the fee", async () => {
    preview = (url) => ({
      ...PREVIEW,
      payment_fee: {
        fee: 50,
        account: url.searchParams.get("fee_account"),
        required: false,
      },
    });
    const onConfirm = show(customerRow(1200));

    await screen.findByText(m.consequence_partial);
    fireEvent.click(confirm());
    expect(onConfirm).toHaveBeenLastCalledWith({});

    fireEvent.click(
      screen.getByRole("radio", { name: m.payment_fee_option_fee }),
    );
    expect(confirm().disabled).toBe(true);
    await screen.findByText(m.consequence_paid);
    fireEvent.click(confirm());
    expect(onConfirm).toHaveBeenLastCalledWith({
      fee_account: "6570",
      fee_amount: 50,
    });
  });

  it("asks for a required fee first and offers no partial", async () => {
    preview = () => ({
      ...PREVIEW,
      lines: [],
      payment_fee: { fee: 50, account: null, required: true },
    });
    show(customerRow(1200));

    await screen.findByText(m.payment_fee_choose_first);
    expect(screen.getAllByRole("radio")).toHaveLength(1);
    expect(confirm().disabled).toBe(true);
  });

  it("replaces the confirm with the storno when a booked row allows it", async () => {
    const onConfirm = show(supplierRow(-1250), {
      alreadyBooked: {
        journalEntryId: "je-1",
        voucher: "A12",
        stornoAllowed: true,
        message: "Raden är redan bokförd på A12.",
      },
    });

    await screen.findByText("Raden är redan bokförd på A12.");
    await screen.findByText(m.booking_title);
    expect(confirm().disabled).toBe(true);
    expect(screen.queryByText(m.consequence_paid)).toBeNull();
    fireEvent.click(
      screen.getByText(
        m.already_booked_storno_and_match.replace("{label}", "A12"),
      ),
    );
    expect(onConfirm).toHaveBeenCalledWith({ storno_existing: true });
  });

  it("opens the verifikat of a booked row the match may not reverse", async () => {
    show(customerRow(1250), {
      alreadyBooked: {
        journalEntryId: "je-1",
        voucher: "A12",
        stornoAllowed: false,
        message: "Raden är redan bokförd på A12.",
      },
    });

    const link = await screen.findByRole("link");
    expect(link.getAttribute("href")).toBe("/bookkeeping/je-1");
  });

  it("asks the duplicate check in the supplier match's reading and books anyway only by force", async () => {
    candidate = {
      journal_entry_id: "je-9",
      voucher_label: "A9",
      entry_date: "2026-05-04",
      description: null,
      amount: 1250,
      bank_account_number: "1930",
      reason: "exact_amount_same_date",
      amount_verified: true,
    };
    const onConfirm = show(supplierRow(-1250));

    fireEvent.click(await screen.findByText(m.create_new_anyway));
    expect(apiFetch).toHaveBeenCalledWith(
      "/transactions/tx-2/duplicate-payment-check?side=supplier",
    );
    expect(onConfirm).toHaveBeenCalledWith({
      force: true,
      expected_journal_entry_id: "je-9",
    });
  });

  it("shows the registration an unbooked supplier invoice gets first", async () => {
    preview = () => ({
      ...PREVIEW,
      registration_entry: {
        entry_date: "2026-05-01",
        description: "Leverantörsfaktura F-77",
        lines: [
          {
            account_number: "2440",
            debit_amount: 0,
            credit_amount: 1250,
            line_description: null,
          },
        ],
      },
    });
    show(supplierRow(-1250));

    await screen.findByText(m.registration_first_title);
    expect(screen.getByText(m.consequence_registration_first)).toBeTruthy();
  });

  it("books the edited rows after Klart, and says no outcome for them", async () => {
    const onConfirm = show(customerRow(1250));

    await screen.findByText(m.consequence_paid);
    fireEvent.click(screen.getByText(m.booking_edit));
    const text = screen.getByDisplayValue("Kundfordran");
    fireEvent.change(text, { target: { value: "Faktura 1001" } });
    fireEvent.click(screen.getByText(m.booking_done_editing));
    expect(screen.queryByText(m.consequence_paid)).toBeNull();
    expect(screen.getByText(m.consequence_book)).toBeTruthy();
    fireEvent.click(confirm());
    expect(onConfirm.mock.calls[0][0].lines[1]).toEqual({
      account_number: "1510",
      debit_amount: 0,
      credit_amount: 1250,
      line_description: "Faktura 1001",
    });
  });

  it("says a settled target is settled and reads nothing for it", () => {
    show(supplierRow(-1250, "paid"));

    expect(screen.getByText(m.target_settled_title)).toBeTruthy();
    expect(confirm().disabled).toBe(true);
    expect(apiFetch).not.toHaveBeenCalled();
  });
});
