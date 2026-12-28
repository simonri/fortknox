// @vitest-environment jsdom
// Fortknox: Accounted has no test of the register. These cover the API paths, the choice against the 20.29 relief,
// the create form's body, the schedule and what booking the year answers.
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
import { FinanceLeaseRegister } from "./FinanceLeaseRegister";

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
const toast = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast }),
}));
const state = vi.hoisted(() => ({ role: "owner", save: vi.fn() }));
vi.mock("@/lib/hooks/use-can-write", () => ({
  useCanWrite: () => ({ canWrite: state.role !== "viewer" }),
}));
vi.mock("@/contexts/CompanyContext", () => ({
  useCompany: () => ({ role: state.role }),
}));
vi.mock("@/components/settings/use-save-settings", () => ({
  useSaveSettings: () => state.save,
}));
vi.mock("@/components/providers/FiscalScopeProvider", () => ({
  useFiscalScope: () => ({
    periodId: "p1",
    period: { name: "2025", period_end: "2025-12-31" },
  }),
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

const BASE = "/bookkeeping/finance-leases";
const strings = sv.finance_leases;

const LEASE = {
  id: "l1",
  name: "Truck",
  start_date: "2025-01-01",
  payment: "1000.00",
  number_of_payments: 36,
  initial_asset: 33871,
  initial_entry_id: null,
};

const json = (data: unknown, status = 200) =>
  new Response(JSON.stringify(data), { status });

function serve(
  list: { capitalisation_chosen: boolean; leases: unknown[] },
  over: Record<string, () => Response> = {},
) {
  const routes: Record<string, () => Response> = {
    [`GET ${BASE}`]: () => json({ data: list }),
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
      <FinanceLeaseRegister />
    </IntlProvider>,
  );

beforeEach(() => {
  state.role = "owner";
  state.save.mockResolvedValue({});
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("FinanceLeaseRegister", () => {
  it("lets an owner choose capitalisation before any lease is added", async () => {
    serve({ capitalisation_chosen: false, leases: [] });
    mount();
    fireEvent.click(
      await screen.findByRole("button", { name: strings.opt_in_action }),
    );
    expect(screen.queryByRole("button", { name: strings.add })).toBeNull();
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(
      within(dialog).getByRole("button", { name: strings.opt_in_confirm }),
    );
    await waitFor(() => expect(apiFetch).toHaveBeenCalledTimes(2));
    expect(state.save).toHaveBeenCalledWith(
      { finance_lease_capitalisation: true },
      { failedTitle: strings.opt_in_failed },
    );
  });

  it("tells a member that an administrator makes the choice", async () => {
    state.role = "member";
    serve({ capitalisation_chosen: false, leases: [] });
    mount();
    expect(
      await screen.findByText(strings.empty_not_chosen_member),
    ).toBeTruthy();
    expect(
      screen.queryByRole("button", { name: strings.opt_in_action }),
    ).toBeNull();
  });

  it("creates a lease with parsed figures and the default accounts", async () => {
    serve(
      { capitalisation_chosen: true, leases: [] },
      { [`POST ${BASE}`]: () => json({ data: LEASE }, 201) },
    );
    mount();
    await screen.findByText(strings.empty_title);
    fireEvent.click(screen.getAllByRole("button", { name: strings.add })[0]);
    const dialog = await screen.findByRole("dialog");
    const type = (label: string, value: string) =>
      fireEvent.change(within(dialog).getByLabelText(label), {
        target: { value },
      });
    type(strings.field_name, " Truck ");
    type(strings.field_start, "2025-01-01");
    fireEvent.click(within(dialog).getByRole("button", { name: strings.save }));
    expect(toast).toHaveBeenCalledWith({
      title: strings.invalid_numbers,
      variant: "destructive",
    });
    expect(sent("POST", BASE)).toBeUndefined();
    type(strings.field_fair_value, "34 000,50");
    type(strings.field_payment, "1000");
    type(strings.field_number_of_payments, "36");
    type(strings.field_rate, "4,25");
    type(strings.field_useful_life, "60");
    fireEvent.click(within(dialog).getByRole("button", { name: strings.save }));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith({ title: strings.created }),
    );
    expect(sent("POST", BASE)).toEqual({
      name: "Truck",
      start_date: "2025-01-01",
      fair_value: 34000.5,
      payment: 1000,
      number_of_payments: 36,
      periods_per_year: 12,
      payments_in_advance: true,
      annual_rate_percent: 4.25,
      guaranteed_residual: 0,
      direct_costs: 0,
      direct_cost_account: null,
      useful_life_months: 60,
      ownership_transfers: false,
      asset_account: "1227",
      accumulated_depreciation_account: "1229",
      liability_account: "2399",
      lease_cost_account: "5220",
      interest_account: "8419",
      accrued_interest_account: "2960",
      depreciation_account: "7836",
    });
  });

  it("shows a lease's schedule, and retries one that failed", async () => {
    let calls = 0;
    serve(
      { capitalisation_chosen: true, leases: [LEASE] },
      {
        [`GET ${BASE}/l1`]: () =>
          calls++ === 0
            ? json({}, 500)
            : json({
                data: {
                  schedule: {
                    rows: [
                      {
                        index: 0,
                        date: "2025-01-01",
                        payment: 1000,
                        interest: 0,
                        amortisation: 1000,
                        liability: 32871,
                      },
                    ],
                  },
                },
              }),
      },
    );
    mount();
    expect(await screen.findByText(strings.start_unbooked)).toBeTruthy();
    fireEvent.click(screen.getByText("Truck"));
    fireEvent.click(
      await screen.findByRole("button", { name: sv.common.retry }),
    );
    expect(await screen.findByText(/^32\s871/)).toBeTruthy();
    fireEvent.click(
      screen.getByRole("button", { name: strings.schedule_close }),
    );
    expect(screen.queryByText("Plan för Truck")).toBeNull();
  });

  it("names every verifikat the year's booking made", async () => {
    serve(
      { capitalisation_chosen: true, leases: [LEASE] },
      {
        [`POST ${BASE}/book`]: () =>
          json({
            data: {
              initial_entries: [{ voucher_series: "A", voucher_number: 3 }],
              year_end_entry: { voucher_series: "A", voucher_number: 4 },
            },
          }),
      },
    );
    mount();
    await screen.findByText("Truck");
    fireEvent.click(screen.getByRole("button", { name: strings.book }));
    const dialog = await screen.findByRole("dialog");
    expect(dialog.textContent).toContain("2025-12-31");
    fireEvent.click(within(dialog).getByRole("button", { name: strings.book }));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith({ title: "Bokfört: A3, A4" }),
    );
    expect(sent("POST", `${BASE}/book`)).toEqual({ fiscal_period_id: "p1" });
  });

  it("says a failed load in the page with a retry", async () => {
    serve(
      { capitalisation_chosen: true, leases: [] },
      { [`GET ${BASE}`]: () => json({}, 500) },
    );
    mount();
    expect(await screen.findByText(strings.load_failed)).toBeTruthy();
    serve({ capitalisation_chosen: true, leases: [LEASE] });
    fireEvent.click(screen.getByRole("button", { name: sv.common.retry }));
    expect(await screen.findByText("Truck")).toBeTruthy();
    expect(toast).not.toHaveBeenCalled();
  });
});
