// @vitest-environment jsdom
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import sv from "@/messages/sv.json";
import InvoicePicker from "./InvoicePicker";
import type { TransactionWithInvoice } from "./transaction-types";

// banking.delta.04: Accounted only reads this component's source in tests. The cases pin what f55bc8614 changed: one
// picker for both directions, the search in the database, a failed read said as one, and several invoices ticked into
// one payment.

const { apiFetch } = vi.hoisted(() => ({ apiFetch: vi.fn() }));
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
const company = { id: "company-1" };
vi.mock("@/contexts/CompanyContext", () => ({
  useCompany: () => ({ company }),
}));

const m = sv.tx_invoice_picker;
const FUTURE = "2099-01-01";

let invoices: (url: URL) => object[] | null;

beforeEach(() => {
  invoices = () => [];
  apiFetch.mockImplementation(async (path: string) => {
    const url = new URL(path, "http://api");
    if (!/open-(supplier-)?invoices$/.test(url.pathname))
      return Response.json({ data: [] });
    const data = invoices(url);
    return data
      ? Response.json({ data })
      : Response.json({ error: "boom" }, { status: 500 });
  });
});
afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

const customer = (id: string, remaining: number, cols: object = {}) => ({
  id,
  invoice_number: id,
  status: "sent",
  currency: "SEK",
  total: remaining,
  remaining_amount: remaining,
  invoice_date: "2026-01-01",
  due_date: FUTURE,
  document_type: "invoice",
  customer: { name: "Kund AB" },
  ...cols,
});
const supplier = (id: string, remaining: number, cols: object = {}) => ({
  id,
  supplier_invoice_number: id,
  status: "approved",
  currency: "SEK",
  total: remaining,
  remaining_amount: remaining,
  invoice_date: "2026-01-01",
  due_date: FUTURE,
  supplier: { name: "Telia AB" },
  ...cols,
});
const tx = (amount: number) =>
  ({
    id: "tx-1",
    amount,
    currency: "SEK",
    amount_sek: null,
  }) as unknown as TransactionWithInvoice;

type Props = React.ComponentProps<typeof InvoicePicker>;
function show(props: Partial<Props> & { transaction: Props["transaction"] }) {
  const all = {
    onSelect: vi.fn(),
    onSelectSeveral: vi.fn(),
    ...props,
  } as unknown as Props;
  render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <InvoicePicker {...all} />
    </IntlProvider>,
  );
  return {
    onSelect: vi.mocked(all.onSelect),
    onSelectSeveral: vi.mocked(all.onSelectSeveral!),
  };
}
const tick = (number: string) =>
  fireEvent.click(
    screen.getByLabelText(m.invoice_pick_aria.replace("{number}", number)),
  );
const matchPicked = () =>
  screen.getByRole("button", { name: /^Matcha/ }) as HTMLButtonElement;

describe("InvoicePicker", () => {
  it("offers supplier invoices for money out, a registered one marked", async () => {
    invoices = () => [supplier("F-1", 500, { status: "registered" })];
    const { onSelect } = show({ kind: "supplier", transaction: tx(-900) });

    fireEvent.click(await screen.findByText("F-1"));

    expect(onSelect.mock.calls[0][0].id).toBe("F-1");
    expect(screen.getByText(/Telia AB/)).toBeTruthy();
    expect(
      screen.getByText(sv.supplier_invoices.status_registered),
    ).toBeTruthy();
    expect(
      screen.getByPlaceholderText(m.search_placeholder_supplier),
    ).toBeTruthy();
    expect(apiFetch.mock.calls[0][0]).toContain("open-supplier-invoices");
  });

  it("reads overdue from the due date, not the stored status", async () => {
    invoices = () => [
      customer("late", 500, { due_date: "2020-01-01" }),
      customer("moved", 500, { status: "overdue" }),
    ];
    show({ transaction: tx(900) });

    const overdue = (number: string) =>
      screen
        .getByText(number)
        .closest("button")
        ?.textContent?.includes(sv.invoices.status_overdue);
    await screen.findByText("late");
    expect(overdue("late")).toBe(true);
    expect(overdue("moved")).toBe(false);
  });

  it("asks the database for the search term, and clears it from the no-hits line", async () => {
    invoices = (url) =>
      url.searchParams.get("q") ? [] : [customer("1001", 500)];
    show({ transaction: tx(500) });
    await screen.findByText("1001");

    fireEvent.change(screen.getByPlaceholderText(m.search_placeholder), {
      target: { value: " 2024 " },
    });

    await screen.findByText('Ingen faktura matchar "2024"');
    fireEvent.click(screen.getByText(sv.common.clear_search));
    expect(await screen.findByText("1001")).toBeTruthy();
    const terms = apiFetch.mock.calls
      .map(([path]) => new URL(path, "http://api"))
      .filter((url) => url.pathname.endsWith("/open-invoices"))
      .map((url) => url.searchParams.get("q"));
    expect(terms).toEqual([null, "2024", null]);
  });

  it("says a failed read, never that there are no open invoices", async () => {
    let fail = true;
    invoices = () => (fail ? null : [customer("1001", 500)]);
    show({ transaction: tx(500) });

    await screen.findByText(sv.common.load_error);
    expect(screen.queryByText(m.empty)).toBeNull();
    fail = false;
    fireEvent.click(screen.getByText(sv.common.retry));
    expect(await screen.findByText("1001")).toBeTruthy();
  });

  it("hands several ticked invoices over, oldest first, once they cover the row", async () => {
    invoices = () => [
      supplier("new", 2500, { due_date: "2099-02-01" }),
      supplier("old", 7500),
      supplier("usd", 10, { currency: "USD" }),
    ];
    const { onSelectSeveral } = show({
      kind: "supplier",
      transaction: tx(-10000),
    });
    await screen.findByText("new");
    // A foreign invoice cannot be ticked into the payment.
    expect(screen.getAllByRole("checkbox")).toHaveLength(2);

    tick("new");
    expect(matchPicked().disabled).toBe(true);
    expect(screen.getByText(/av bankraden saknar faktura/)).toBeTruthy();
    tick("old");
    expect(screen.getByText(m.invoices_picked_exact)).toBeTruthy();
    fireEvent.click(matchPicked());

    expect(onSelectSeveral).toHaveBeenCalledWith([
      { kind: "supplier_invoice", supplier_invoice_id: "old", amount: 7500 },
      { kind: "supplier_invoice", supplier_invoice_id: "new", amount: 2500 },
    ]);
  });

  it("keeps a ticked invoice in the list and the sum when a search leaves it out", async () => {
    invoices = (url) =>
      url.searchParams.get("q")
        ? [customer("2002", 400)]
        : [customer("1001", 600)];
    show({ transaction: tx(1000) });
    await screen.findByText("1001");
    tick("1001");

    fireEvent.change(screen.getByPlaceholderText(m.search_placeholder), {
      target: { value: "2002" },
    });
    await screen.findByText("2002");
    expect(screen.getByText("1001")).toBeTruthy();
    tick("2002");

    await waitFor(() =>
      expect(screen.getByText(m.invoices_picked_exact)).toBeTruthy(),
    );
  });
});
