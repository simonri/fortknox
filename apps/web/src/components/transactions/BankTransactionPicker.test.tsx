// @vitest-environment jsdom
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import sv from "@/messages/sv.json";
import BankTransactionPicker from "./BankTransactionPicker";

// banking.web.03: BankTransactionPicker has no Accounted test. These cases pin what the component did with the rows
// its supabase-js read handed back (now GET /transactions/unmatched-outgoing, pinned in
// test_transactions_page_reads.py): same-currency rows first by amount proximity, the diff/match/currency labels,
// the search filter and its two empty states.

const read = vi.fn();
vi.mock("@/lib/transactions/page-reads", () => ({
  fetchUnmatchedOutgoingTransactions: () => read(),
}));
// One company object, as the context hands out: the read re-runs whenever `company` changes identity.
const company = { id: "co-1", name: "Alfa AB" };
vi.mock("@/contexts/CompanyContext", () => ({
  useCompany: () => ({ company }),
}));

const ROWS = [
  {
    id: "usd",
    date: "2026-03-09",
    description: "Stripe USD",
    amount: -100,
    currency: "USD",
  },
  {
    id: "far",
    date: "2026-03-08",
    description: "Hyra mars",
    amount: -5000,
    currency: "SEK",
  },
  {
    id: "exact",
    date: "2026-03-01",
    description: "Leverantör AB",
    amount: -1250,
    currency: "SEK",
  },
];

beforeEach(() => {
  read.mockReset();
});
afterEach(cleanup);

function renderPicker(onPick = vi.fn()) {
  // The kit dialog's close button reads common.close (web_shell.delta.02).
  render(
    <IntlProvider locale="sv" messages={sv}>
      <BankTransactionPicker
        open
        onOpenChange={() => {}}
        targetAmount={1250}
        targetCurrency="SEK"
        onPick={onPick}
      />
    </IntlProvider>,
  );
  return onPick;
}

describe("BankTransactionPicker", () => {
  it("ranks same-currency rows by amount proximity ahead of other currencies, with their labels", async () => {
    read.mockResolvedValue({ data: ROWS, error: null });
    renderPicker();
    const rows = await Promise.all(
      ["Leverantör AB", "Hyra mars", "Stripe USD"].map(
        async (d) =>
          (await screen.findByText(d)).closest("button") as HTMLElement,
      ),
    );
    const all = screen.getAllByRole("button");
    expect(rows.map((r) => all.indexOf(r))).toEqual(
      [...rows.map((r) => all.indexOf(r))].sort((a, b) => a - b),
    );
    expect(
      within(rows[0] as HTMLElement).getByText("Belopp matchar"),
    ).toBeDefined();
    expect(within(rows[1] as HTMLElement).getByText(/^Diff /)).toBeDefined();
    expect(
      within(rows[2] as HTMLElement).getByText("Annan valuta"),
    ).toBeDefined();
  });

  it("hands the picked row's id back", async () => {
    read.mockResolvedValue({ data: ROWS, error: null });
    const onPick = renderPicker();
    fireEvent.click(await screen.findByText("Hyra mars"));
    expect(onPick).toHaveBeenCalledWith("far");
  });

  it("filters on the description and names the search when nothing matches", async () => {
    read.mockResolvedValue({ data: ROWS, error: null });
    renderPicker();
    await screen.findByText("Leverantör AB");
    const search = screen.getByPlaceholderText("Sök på beskrivning...");
    fireEvent.change(search, { target: { value: "hyra" } });
    expect(screen.queryByText("Leverantör AB")).toBeNull();
    expect(screen.getByText("Hyra mars")).toBeDefined();
    fireEvent.change(search, { target: { value: "xyz" } });
    expect(screen.getByText('Inga transaktioner matchar "xyz".')).toBeDefined();
  });

  it("shows the no-candidates text when the read fails or is empty", async () => {
    read.mockResolvedValue({ data: null, error: { message: "boom" } });
    renderPicker();
    expect(
      await screen.findByText(
        "Inga okategoriserade utgifts­transaktioner hittades.",
      ),
    ).toBeDefined();
  });
});
