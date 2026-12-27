// @vitest-environment jsdom
// Fortknox: Accounted has no test of the register. These cover the API paths, the form's body and which line the page
// shows for a refused year, amounts outside the register and a failed load.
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
import type {
  ContractRevenueYearPreview,
  ContractRow,
} from "@/lib/bokslut/pagaende-arbeten/types";
import sv from "@/messages/sv.json";
import { ContractRevenueRegister } from "./ContractRevenueRegister";

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
const toast = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast }),
}));
const state = vi.hoisted(() => ({ canWrite: true }));
vi.mock("@/lib/hooks/use-can-write", () => ({
  useCanWrite: () => ({ canWrite: state.canWrite }),
}));
vi.mock("@/components/providers/FiscalScopeProvider", () => ({
  useFiscalScope: () => ({ periodId: "p 1", period: null }),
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

const BASE = "/bookkeeping/contract-revenue";
const strings = sv.contract_revenue;

const CONTRACT: ContractRow = {
  id: "k1",
  company_id: "c1",
  name: "Bryggan",
  kind: "fast_pris",
  figures_as_of: "2025-12-31",
  contract_value: "100000.00",
  expected_total_cost: 80000,
  costs_to_date: 40000,
  billed_to_date: 30000,
  retained_amounts: 0,
  reliable_outcome: true,
  grade_method: "undersokning",
  stated_grade: "0.5",
  reimbursable_costs: null,
  value_worked: null,
  substantially_complete: false,
};

const PREVIEW: ContractRevenueYearPreview = {
  method: "successiv",
  balansdag: "2025-12-31",
  framework: "k3",
  revenue_account: "3790",
  positions: [
    {
      id: "k1",
      name: "Bryggan",
      fardigstallandegrad_procent: 50,
      upparbetad_intakt: 50000,
      netto: 20000,
      befarad_forlust: 0,
      balanserade_utgifter: 0,
      fakturerat_skuld: 0,
    },
  ],
  lines: [
    {
      account_number: "1620",
      debit_amount: 20000,
      credit_amount: 0,
      line_description: "x",
    },
    {
      account_number: "3790",
      debit_amount: 0,
      credit_amount: 20000,
      line_description: "x",
    },
  ],
  issues: [],
  stated_on_other_day: [],
  unregistered: [],
};

const json = (data: unknown, status = 200) =>
  new Response(JSON.stringify(data), { status });

function serve(over: Record<string, () => Response> = {}) {
  const routes: Record<string, () => Response> = {
    [`GET ${BASE}`]: () =>
      json({
        data: {
          settings: { method: "successiv", revenue_account: "3790" },
          contracts: [CONTRACT],
        },
      }),
    [`GET ${BASE}/year?fiscal_period_id=p%201`]: () => json({ data: PREVIEW }),
    ...over,
  };
  apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
    const key = `${init?.method ?? "GET"} ${path}`;
    const answer = routes[key];
    if (!answer) throw new Error(`unexpected ${key}`);
    return answer();
  });
}

const sent = (method: string, path: string) => {
  const call = apiFetch.mock.calls.find(
    ([p, init]) => p === path && init?.method === method,
  );
  return call ? JSON.parse(call[1].body) : undefined;
};

const mount = () =>
  render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <ContractRevenueRegister />
    </IntlProvider>,
  );

beforeEach(() => {
  state.canWrite = true;
  serve();
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("ContractRevenueRegister", () => {
  it("lists the uppdrag and what booking the year would do", async () => {
    mount();
    expect(await screen.findByText("50 %")).toBeTruthy();
    expect(screen.getAllByText("Bryggan")).toHaveLength(2);
    expect(screen.getByText("1620")).toBeTruthy();
    expect(screen.queryByText(strings.not_configured_attn)).toBeNull();
  });

  it("asks for method and account before anything is saved, and saves them", async () => {
    serve({
      [`GET ${BASE}`]: () => json({ data: { settings: null, contracts: [] } }),
      [`PUT ${BASE}`]: () =>
        json({ data: { method: "successiv", revenue_account: "3790" } }),
    });
    mount();
    expect(await screen.findByText(strings.not_configured_attn)).toBeTruthy();
    expect(screen.getByText(strings.empty_title)).toBeTruthy();
    expect(screen.queryByRole("button", { name: strings.book })).toBeNull();
    fireEvent.change(document.getElementById("contract-revenue-account")!, {
      target: { value: "3790" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: strings.settings_save }),
    );
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith({ title: strings.settings_saved }),
    );
    expect(sent("PUT", BASE)).toEqual({
      method: "successiv",
      revenue_account: "3790",
    });
    expect(
      await screen.findByRole("button", { name: strings.book }),
    ).toBeTruthy();
  });

  it("sends an edited uppdrag with its stated grade as a share and its amounts as numbers", async () => {
    serve({ [`PUT ${BASE}/contracts/k1`]: () => json({ data: CONTRACT }) });
    mount();
    fireEvent.click(await screen.findByRole("button", { name: strings.edit }));
    const dialog = await screen.findByRole("dialog");
    const grade = within(dialog).getByLabelText(
      strings.field_grade,
    ) as HTMLInputElement;
    expect(grade.value).toBe("50");
    fireEvent.change(grade, { target: { value: "62,5" } });
    fireEvent.change(within(dialog).getByLabelText(strings.field_billed), {
      target: { value: "30 500,50" },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: strings.save }));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith({ title: strings.saved }),
    );
    expect(sent("PUT", `${BASE}/contracts/k1`)).toEqual({
      name: "Bryggan",
      kind: "fast_pris",
      figures_as_of: "2025-12-31",
      contract_value: 100000,
      expected_total_cost: 80000,
      costs_to_date: 40000,
      billed_to_date: 30500.5,
      retained_amounts: 0,
      reliable_outcome: true,
      grade_method: "undersokning",
      stated_grade: 0.625,
      reimbursable_costs: null,
      value_worked: null,
      substantially_complete: false,
    });
  });

  it("starts a new uppdrag on the balansdag and refuses a figure that is no number", async () => {
    mount();
    await screen.findByText("50 %");
    fireEvent.click(screen.getByRole("button", { name: strings.add }));
    const dialog = await screen.findByRole("dialog");
    expect(
      (within(dialog).getByLabelText(strings.field_as_of) as HTMLInputElement)
        .value,
    ).toBe("2025-12-31");
    fireEvent.change(within(dialog).getByLabelText(strings.field_name), {
      target: { value: "Nytt" },
    });
    fireEvent.change(within(dialog).getByLabelText(strings.field_costs), {
      target: { value: "abc" },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: strings.save }));
    expect(toast).toHaveBeenCalledWith({
      title: strings.invalid_numbers,
      variant: "destructive",
    });
    expect(sent("POST", `${BASE}/contracts`)).toBeUndefined();
  });

  it("books the year after naming the amounts the register does not hold", async () => {
    serve({
      [`GET ${BASE}/year?fiscal_period_id=p%201`]: () =>
        json({
          data: {
            ...PREVIEW,
            unregistered: [{ account: "2290", amount: -500 }],
          },
        }),
      [`POST ${BASE}/year`]: () =>
        json({ data: { voucher_series: "A", voucher_number: 7 } }),
    });
    mount();
    expect(await screen.findByText(/2290/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: strings.book }));
    const dialog = await screen.findByRole("dialog");
    expect(dialog.textContent).toContain("2290");
    fireEvent.click(within(dialog).getByRole("button", { name: strings.book }));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith({ title: "Bokfört: A7" }),
    );
    expect(sent("POST", `${BASE}/year`)).toEqual({ fiscal_period_id: "p 1" });
  });

  it("does not book a K2 year", async () => {
    serve({
      [`GET ${BASE}/year?fiscal_period_id=p%201`]: () =>
        json({ data: { ...PREVIEW, framework: "k2" } }),
    });
    mount();
    expect(await screen.findByText(/upprättas enligt K2/)).toBeTruthy();
    expect(
      (screen.getByRole("button", { name: strings.book }) as HTMLButtonElement)
        .disabled,
    ).toBe(true);
  });

  it("says why the server refused the year, and offers a retry when it only failed", async () => {
    const refusal = {
      error: { code: "X", message: "Året är inte öppet.", message_en: "No." },
    };
    const year = `GET ${BASE}/year?fiscal_period_id=p%201`;
    serve({ [year]: () => json(refusal, 409) });
    mount();
    await waitFor(() =>
      expect(
        apiFetch.mock.calls.some(([path]) => String(path).includes("/year")),
      ).toBe(true),
    );
    await waitFor(() =>
      expect(
        (
          screen.getByRole("button", {
            name: strings.book,
          }) as HTMLButtonElement
        ).disabled,
      ).toBe(true),
    );
    expect(await screen.findByText("Året är inte öppet.")).toBeTruthy();
    expect(screen.queryByText(sv.common.refresh_failed)).toBeNull();
    cleanup();
    serve({ [year]: () => json(refusal, 503) });
    mount();
    expect(await screen.findByText(sv.common.refresh_failed)).toBeTruthy();
    expect(screen.getByRole("button", { name: sv.common.retry })).toBeTruthy();
  });

  it("offers a viewer nothing to change", async () => {
    state.canWrite = false;
    mount();
    await screen.findByText("50 %");
    for (const name of [
      strings.add,
      strings.book,
      strings.edit,
      strings.delete,
      strings.settings_save,
      strings.settings_remove,
    ])
      expect(screen.queryByRole("button", { name })).toBeNull();
  });
});
