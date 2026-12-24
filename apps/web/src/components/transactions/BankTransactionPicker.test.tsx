// @vitest-environment jsdom
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import sv from "@/messages/sv.json";
import BankTransactionPicker from "./BankTransactionPicker";

// banking.web.03: BankTransactionPicker has no Accounted test. These cases pin what the component does with the rows
// searchUnmatchedOutgoingTransactions hands back (its own test and the route's pin the query): same-currency rows first
// by amount proximity, the diff/match/currency labels, the search that goes to the database, and what stands in place
// of the rows when none come back or the read fails.

const read = vi.fn();
vi.mock("@/lib/transactions/outgoing-transaction-search", () => ({
  searchUnmatchedOutgoingTransactions: (term: string) => read(term),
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
    read.mockResolvedValue({ rows: ROWS, capped: false });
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
    read.mockResolvedValue({ rows: ROWS, capped: false });
    const onPick = renderPicker();
    fireEvent.click(await screen.findByText("Hyra mars"));
    expect(onPick).toHaveBeenCalledWith("far");
  });

  it("sends the search to the database and names it when nothing matches", async () => {
    read.mockImplementation(async (term: string) => ({
      rows:
        term === ""
          ? ROWS
          : term === "hyra"
            ? [{ ...ROWS[1], id: "old", description: "Hyra januari" }]
            : [],
      capped: false,
    }));
    renderPicker();
    await screen.findByText("Leverantör AB");
    const search = screen.getByPlaceholderText("Sök på beskrivning...");
    fireEvent.change(search, { target: { value: " hyra " } });
    // A row the default list never held.
    expect(await screen.findByText("Hyra januari")).toBeDefined();
    expect(screen.queryByText("Leverantör AB")).toBeNull();
    expect(read).toHaveBeenLastCalledWith("hyra");
    fireEvent.change(search, { target: { value: "xyz" } });
    expect(
      await screen.findByText('Inga transaktioner matchar "xyz".'),
    ).toBeDefined();
    fireEvent.click(screen.getByText(sv.common.clear_search));
    expect(await screen.findByText("Leverantör AB")).toBeDefined();
  });

  it("shows the no-candidates text when there are none", async () => {
    read.mockResolvedValue({ rows: [], capped: false });
    renderPicker();
    expect(
      await screen.findByText(
        "Inga okategoriserade utgifts­transaktioner hittades.",
      ),
    ).toBeDefined();
  });

  it("says when the rows could not be read, and reads them again on request", async () => {
    read.mockRejectedValueOnce(new Error("boom"));
    renderPicker();
    expect(await screen.findByText(sv.common.load_error)).toBeDefined();
    read.mockResolvedValue({ rows: ROWS, capped: false });
    fireEvent.click(screen.getByText(sv.common.retry));
    expect(await screen.findByText("Leverantör AB")).toBeDefined();
    await waitFor(() =>
      expect(screen.queryByText(sv.common.load_error)).toBeNull(),
    );
  });
});
