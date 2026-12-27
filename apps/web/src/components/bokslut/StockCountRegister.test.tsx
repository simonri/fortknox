// @vitest-environment jsdom
// Fortknox: Accounted tests the list's arithmetic (stock-count/valuation.test.ts), not the register. These cover the
// draft's form and paste, signing by hand and with BankID, booking, the files and a failed load.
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
import { StockCountRegister } from "./StockCountRegister";

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
const openApiFile = vi.hoisted(() => vi.fn());
vi.mock("@/lib/bookkeeping/api-file", () => ({ openApiFile }));
const fetchSigningAvailability = vi.hoisted(() => vi.fn());
vi.mock("@/components/signing/signing-client", () => ({
  fetchSigningAvailability,
}));
const toast = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast }),
}));
const state = vi.hoisted(() => ({
  canWrite: true,
  scope: {} as Record<string, unknown>,
}));
vi.mock("@/lib/hooks/use-can-write", () => ({
  useCanWrite: () => ({ canWrite: state.canWrite }),
}));
vi.mock("@/components/providers/FiscalScopeProvider", () => ({
  useFiscalScope: () => state.scope,
}));
vi.mock("@/components/ui/empty-state", () => ({
  EmptyNoFiscalYear: () => <p>inget räkenskapsår</p>,
  EmptyState: ({ title }: { title: string }) => <p>{title}</p>,
  LoadError: ({ title, onRetry }: { title: string; onRetry: () => void }) => (
    <button type="button" onClick={onRetry}>
      retry: {title}
    </button>
  ),
}));
vi.mock("@tanstack/react-router", () => ({
  Link: ({
    params,
    children,
  }: {
    params: { id: string };
    children: React.ReactNode;
  }) => <a href={`/bookkeeping/${params.id}`}>{children}</a>,
}));
vi.mock("@fortknox/ui/components/page-header", () => ({
  PageHeader: ({
    title,
    action,
  }: {
    title: string;
    action: React.ReactNode;
  }) => (
    <header>
      <h1>{title}</h1>
      {action}
    </header>
  ),
}));

const BASE = "/bookkeeping/inventory-counts";
const LIST = `GET ${BASE}?fiscal_period_id=p1`;
const strings = sv.stock_count;

const COUNT = {
  id: "i1",
  fiscal_period_id: "p1",
  balance_date: "2025-12-31",
  count_date: "2025-12-31",
  roll_forward_note: null,
  note: null,
  status: "draft",
  signer_name: null as string | null,
  signed_at: null as string | null,
  signed_document_id: null as string | null,
  signing_request_id: null as string | null,
  journal_entry_id: null as string | null,
  rows: [
    {
      position: 1,
      description: "Skruv",
      category: "goods_for_resale",
      unit: "st",
      quantity: 10,
      unit_cost: 2.5,
      write_down_percent: 0,
      value: 25,
      article_id: "a1",
    },
  ],
  totals: [
    { category: "goods_for_resale", cost: 25, write_down: 0, value: 25 },
  ],
  total_value: 25,
};
const ADJUSTMENT = {
  category: "goods_for_resale",
  stock_account: "1460",
  change_account: "4960",
  counted: 25,
  ledger: 0,
  adjustment: 25,
};

const json = (data: unknown, status = 200) =>
  new Response(JSON.stringify(data), { status });

function serve(
  count: Partial<typeof COUNT> | null = {},
  over: Record<string, () => Response> = {},
) {
  const view = count && { ...COUNT, ...count };
  const routes: Record<string, () => Response> = {
    [LIST]: () =>
      json({
        data: {
          counts: view ? [{ ...view, row_count: view.rows.length }] : [],
        },
      }),
    [`GET ${BASE}/i1`]: () =>
      json({ data: { count: view, booking: { adjustments: [ADJUSTMENT] } } }),
    ...over,
  };
  apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
    const key = `${init?.method ?? "GET"} ${path}`;
    const answer = routes[key];
    if (!answer) throw new Error(`unexpected ${key}`);
    return answer();
  });
}
const bodyOf = (method: string, path: string) =>
  apiFetch.mock.calls.find(
    ([p, init]) => p === path && init?.method === method,
  )?.[1].body;

const mount = () =>
  render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <StockCountRegister />
    </IntlProvider>,
  );
const button = (name: string) =>
  screen.getByRole("button", { name }) as HTMLButtonElement;
const type = (label: string, value: string, index = 0) =>
  fireEvent.change(screen.getAllByLabelText(label)[index], {
    target: { value },
  });
const signDialog = async () => {
  fireEvent.click(await screen.findByRole("button", { name: strings.sign }));
  const dialog = within(await screen.findByRole("dialog"));
  fireEvent.change(dialog.getByLabelText(strings.signer_name), {
    target: { value: " Ada " },
  });
  return dialog;
};

beforeEach(() => {
  state.canWrite = true;
  state.scope = {
    periodId: "p1",
    period: { period_end: "2025-12-31" },
    ready: true,
  };
  fetchSigningAvailability.mockRejectedValue(new Error("off"));
  serve();
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("StockCountRegister", () => {
  it("shows the list with what booking it would do", async () => {
    mount();
    expect(await screen.findByText("Skruv")).toBeTruthy();
    expect(screen.getByText("1460 / 4960")).toBeTruthy();
    expect(button(strings.edit)).toBeTruthy();
    expect(screen.queryByText(strings.earlier_counts)).toBeNull();
  });

  it("saves a new count from typed and pasted rows, asking for the roll-forward of another day", async () => {
    serve(null, { [`POST ${BASE}`]: () => json({ data: { id: "i1" } }) });
    mount();
    await screen.findByText(strings.empty_title);
    fireEvent.click(button(strings.new));
    expect(screen.queryByLabelText(strings.field_roll_forward)).toBeNull();
    type(strings.field_count_date, "2026-01-02");
    type(strings.field_roll_forward, " Två sålda ");
    type(strings.col_description, "Mutter");
    type(strings.col_quantity, "3");
    type(strings.col_unit_cost, "1,50");
    type(strings.col_write_down, "10");
    type(strings.paste_label, "Bricka;5;2,00\ntrasig rad");
    fireEvent.click(button(strings.paste_apply));
    expect(toast).toHaveBeenCalledWith({
      title: strings.paste_rejected
        .replace("{count}", "1")
        .replace("{lines}", "2"),
      variant: "destructive",
    });
    fireEvent.click(button(strings.save));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith({ title: strings.saved }),
    );
    expect(JSON.parse(bodyOf("POST", BASE))).toEqual({
      fiscal_period_id: "p1",
      count_date: "2026-01-02",
      roll_forward_note: "Två sålda",
      note: null,
      rows: [
        {
          description: "Mutter",
          category: "goods_for_resale",
          unit: null,
          quantity: 3,
          unit_cost: 1.5,
          write_down_percent: 10,
          article_id: null,
        },
        {
          description: "Bricka",
          category: "goods_for_resale",
          unit: null,
          quantity: 5,
          unit_cost: 2,
          write_down_percent: 0,
          article_id: null,
        },
      ],
    });
  });

  it("does not send a row whose number cannot be read", async () => {
    mount();
    await screen.findByText("Skruv");
    fireEvent.click(button(strings.edit));
    expect(
      (screen.getByLabelText(strings.col_unit_cost) as HTMLInputElement).value,
    ).toBe("2,5");
    type(strings.col_write_down, "101");
    fireEvent.click(button(strings.save));
    expect(toast).toHaveBeenCalledWith({
      title: strings.invalid_numbers,
      variant: "destructive",
    });
    expect(bodyOf("PUT", `${BASE}/i1`)).toBeUndefined();
  });

  it("signs by hand as a form when BankID is not open", async () => {
    serve({}, { [`POST ${BASE}/i1/sign`]: () => json({ data: {} }) });
    mount();
    const dialog = await signDialog();
    expect(dialog.queryByRole("tablist")).toBeNull();
    fireEvent.change(dialog.getByLabelText(strings.signed_on), {
      target: { value: "2026-01-05" },
    });
    fireEvent.click(dialog.getByRole("button", { name: strings.sign }));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith({ title: strings.sign_done }),
    );
    const body = bodyOf("POST", `${BASE}/i1/sign`) as FormData;
    expect([...body.entries()]).toEqual([
      ["signer_name", "Ada"],
      ["signed_on", "2026-01-05"],
    ]);
  });

  it("starts a BankID signing where it is open", async () => {
    fetchSigningAvailability.mockResolvedValue({ available: true });
    serve(
      {},
      { [`POST ${BASE}/i1/bankid`]: () => json({ data: { signers: [] } }) },
    );
    mount();
    const dialog = await signDialog();
    fireEvent.click(dialog.getByRole("button", { name: strings.sign_bankid }));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith({ title: strings.bankid_started }),
    );
    expect(JSON.parse(bodyOf("POST", `${BASE}/i1/bankid`))).toEqual({
      signer_name: "Ada",
      email: null,
    });
  });

  it("locks a count that waits for BankID, and can cancel the signing", async () => {
    serve(
      { signing_request_id: "s1" },
      { "POST /signing-requests/s1/cancel": () => json({ data: {} }) },
    );
    mount();
    fireEvent.click(
      await screen.findByRole("button", { name: strings.bankid_cancel }),
    );
    expect(screen.queryByRole("button", { name: strings.edit })).toBeNull();
    expect(screen.queryByRole("button", { name: strings.sign })).toBeNull();
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith({ title: strings.bankid_cancelled }),
    );
  });

  it("books a signed count and opens its files through the API", async () => {
    openApiFile.mockResolvedValue({ ok: true, filename: null });
    serve(
      {
        status: "signed",
        signer_name: "Ada",
        signed_at: "2026-01-05T10:00:00Z",
        signed_document_id: "d1",
      },
      {
        [`POST ${BASE}/i1/book`]: () =>
          json({
            data: {
              journal_entry_id: "e1",
              voucher_series: "A",
              voucher_number: 7,
            },
          }),
      },
    );
    mount();
    expect(await screen.findByText("Signerad av Ada 2026-01-05")).toBeTruthy();
    fireEvent.click(screen.getByText(strings.pdf));
    expect(openApiFile).toHaveBeenLastCalledWith(`${BASE}/i1/pdf`, {
      newTab: false,
    });
    fireEvent.click(screen.getByText(strings.signed_copy_open));
    expect(openApiFile).toHaveBeenLastCalledWith("/documents/d1/inline", {
      newTab: true,
    });
    fireEvent.click(button(strings.book));
    const dialog = within(await screen.findByRole("dialog"));
    fireEvent.click(dialog.getByRole("button", { name: strings.book }));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith({
        title: strings.book_done.replace("{voucher}", "A7"),
      }),
    );
  });

  it("deletes a draft after asking", async () => {
    serve({}, { [`DELETE ${BASE}/i1`]: () => json({ data: {} }) });
    mount();
    fireEvent.click(
      await screen.findByRole("button", { name: strings.delete }),
    );
    const dialog = within(await screen.findByRole("dialog"));
    fireEvent.click(dialog.getByRole("button", { name: strings.delete }));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith({ title: strings.deleted }),
    );
  });

  it("offers a viewer nothing to change", async () => {
    state.canWrite = false;
    mount();
    await screen.findByText("Skruv");
    for (const name of [strings.sign, strings.edit, strings.delete])
      expect(screen.queryByRole("button", { name })).toBeNull();
  });

  it("says a failed load in the page and loads again", async () => {
    serve({}, { [LIST]: () => json({}, 500) });
    mount();
    const retry = await screen.findByRole("button", {
      name: `retry: ${strings.load_failed}`,
    });
    serve();
    fireEvent.click(retry);
    expect(await screen.findByText("Skruv")).toBeTruthy();
  });

  it("says so when no year has begun", async () => {
    state.scope = { periodId: null, period: null, ready: true };
    mount();
    expect(await screen.findByText("inget räkenskapsår")).toBeTruthy();
    expect(apiFetch).not.toHaveBeenCalled();
  });
});
