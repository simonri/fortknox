// @vitest-environment jsdom

import { TooltipProvider } from "@fortknox/ui/components/tooltip-provider";
import { QueryClientProvider } from "@tanstack/react-query";
import {
  createMemoryHistory,
  createRootRoute,
  createRouter,
  type RouteComponent,
  RouterProvider,
} from "@tanstack/react-router";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import type { ReactNode } from "react";
import { Suspense } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { OpeningBalancesPanel } from "@/components/salary/OpeningBalancesPanel";
import sv from "@/messages/sv.json";
import { makeQueryClient } from "@/providers/react-query";
import { Route as EmployeeRoute } from "@/routes/_app/salary/employees/$id";
import { Route as EmployeesRoute } from "@/routes/_app/salary/employees/index";
import { Route as RunEmployeeRoute } from "@/routes/_app/salary/runs/$id/employees/$employeeId";
import { Route as RunRoute } from "@/routes/_app/salary/runs/$id/index";

/**
 * salary.web.01 smoke mounts (no Accounted test renders these pages): each salary page mounts with the components of
 * salary.web.02-04 it renders, against the API reads mocked at apiFetch, and shows its sections. A provider, stub or
 * params wiring a component needs at render time fails here, where tsc cannot see it.
 */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));

const searchParams = vi.hoisted(() => ({ value: new URLSearchParams() }));
vi.mock("@/lib/navigation/app-router", () => ({
  useAppRouter: () => ({ push: vi.fn(), replace: vi.fn(), refresh: vi.fn() }),
}));
vi.mock("@/lib/navigation/use-search-params", () => ({
  useSearchParams: () => searchParams.value,
  usePathname: () => "/salary/runs/run-1",
}));
vi.mock("@/components/auth/HrefLink", () => ({
  Link: ({ href, children }: { href: string; children: ReactNode }) => (
    <a href={href}>{children}</a>
  ),
}));
vi.mock("@/contexts/CompanyContext", async (importOriginal) => {
  const actual =
    await importOriginal<typeof import("@/contexts/CompanyContext")>();
  const value = {
    company: { id: "c1", name: "Testbolaget AB", entity_type: "aktiebolag" },
    role: "owner",
    companies: [],
    isTeamMember: false,
    team: null,
    isSandbox: false,
    capabilities: [],
  };
  return {
    ...actual,
    useCompany: () => value,
    useCompanyOptional: () => value,
  };
});

const EMPLOYEE = {
  id: "e1",
  first_name: "Anna",
  last_name: "Andersson",
  personnummer_masked: "19900101-XXXX",
  employment_type: "employee",
  employment_start: "2025-01-01",
  employment_end: null,
  employment_degree: 100,
  hours_per_week: 40,
  workdays_per_week: 5,
  salary_type: "monthly",
  monthly_salary: 30000,
  hourly_rate: null,
  vacation_rule: "procentregeln",
  vacation_days_per_year: 25,
  vacation_pay_rate: null,
  f_skatt_status: "a_skatt",
  is_sidoinkomst: false,
  tax_table_number: 33,
  tax_column: 1,
  tax_municipality: "Stockholm",
  jamkning_percentage: null,
  jamkning_valid_from: null,
  jamkning_valid_to: null,
  email: "anna@example.se",
  phone: null,
  address_line1: null,
  postal_code: null,
  city: null,
  clearing_number: "8327",
  bank_account_number: "9999999999",
  default_dimensions: {},
};

const SRE = {
  id: "sre-1",
  salary_run_id: "run-1",
  employee_id: "e1",
  gross_salary: 30000,
  tax_withheld: 7000,
  tax_withheld_override: null,
  net_salary: 23000,
  avgifter_amount: 9426,
  avgifter_amount_override: null,
  avgifter_basis: 30000,
  avgifter_basis_override: null,
  override_reason: null,
  vacation_accrual: 0,
  vacation_accrual_avgifter: 0,
  monthly_salary: 30000,
  employment_degree: 100,
  salary_type: "monthly",
  sick_days: 0,
  vab_days: 0,
  parental_days: 0,
  calculation_breakdown: {
    steps: [{ label: "Bruttolön", formula: "30000", output: 30000 }],
  },
  line_items: [],
  employee: { ...EMPLOYEE },
};

function run(overrides: Record<string, unknown> = {}) {
  return {
    id: "run-1",
    status: "draft",
    period_year: 2026,
    period_month: 9,
    payment_date: "2026-09-25",
    total_gross: 30000,
    total_net: 23000,
    total_tax: 7000,
    total_avgifter: 9426,
    calculation_params: null,
    agi_generated_at: null,
    agi_submitted_at: null,
    payment_file_format: null,
    payment_file_generated_at: null,
    employees: [SRE],
    ...overrides,
  };
}

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status });
}

function respondWith(routes: Record<string, unknown>) {
  apiFetch.mockImplementation(async (path: string) => {
    const bare = path.split("?")[0];
    if (bare in routes) return json(routes[bare]);
    if (bare === "/salary/employees") return json({ data: [EMPLOYEE] });
    if (bare === "/settings") return json({ data: {} });
    return json({ error: "Not found" }, 404);
  });
}

/** The page inside a one-route memory router: components link with the router's Link, as in the app. */
async function mount(Page: RouteComponent | undefined) {
  if (!Page) throw new Error("no component");
  await (Page as { preload?: () => Promise<void> | undefined }).preload?.();
  const root = createRootRoute({
    component: () => (
      <Suspense>
        <Page />
      </Suspense>
    ),
  });
  const router = createRouter({
    routeTree: root,
    history: createMemoryHistory({ initialEntries: ["/"] }),
  });
  const rendered = render(
    <QueryClientProvider client={makeQueryClient()}>
      <IntlProvider
        locale="sv"
        messages={sv}
        onError={() => {}}
        timeZone="Europe/Stockholm"
      >
        <TooltipProvider>
          <RouterProvider router={router} />
        </TooltipProvider>
      </IntlProvider>
    </QueryClientProvider>,
  );
  await router.load();
  return rendered;
}

beforeEach(() => {
  // useAgiSubmission and the browser download helpers call fetch directly; nothing is connected in a test.
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => json({ error: "Not found" }, 404)),
  );
});

afterEach(() => {
  cleanup();
  apiFetch.mockReset();
  searchParams.value = new URLSearchParams();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("/salary/runs/$id", () => {
  it("mounts a draft run with its header, rail, figures and employee table", async () => {
    vi.spyOn(RunRoute, "useParams").mockReturnValue({ id: "run-1" } as never);
    respondWith({ "/salary/runs/run-1": { data: run() } });
    await mount(RunRoute.options.component);
    expect(await screen.findByText("Anställda (1)")).toBeTruthy();
    expect(screen.getAllByText("Anna Andersson").length).toBeGreaterThan(0);
  });

  it("mounts a booked run with the payment file, tax payment, AGI and calculation sections", async () => {
    vi.spyOn(RunRoute, "useParams").mockReturnValue({ id: "run-1" } as never);
    respondWith({
      "/salary/runs/run-1": {
        data: run({
          status: "booked",
          calculation_params: {},
          agi_generated_at: "2026-10-01T10:00:00Z",
          booked_at: "2026-09-30T10:00:00Z",
        }),
      },
      "/salary/runs/run-1/preview": {
        data: {
          booked: true,
          salaryEntry: null,
          avgifterEntry: null,
          vacationEntry: null,
          pensionEntry: null,
        },
      },
    });
    await mount(RunRoute.options.component);
    // Paid or booked: the payment file is one line that folds the panel out.
    expect(
      await screen.findByRole("button", {
        name: sv.salary_payments.settled_label,
      }),
    ).toBeTruthy();
    expect(
      await screen.findByText("Inbetalning till Skattekontot"),
    ).toBeTruthy();
    expect(
      await screen.findAllByText("Arbetsgivardeklaration (AGI)"),
    ).not.toHaveLength(0);
    // The underlag is reference: folded until asked for.
    expect(
      screen.queryByText(sv.salary_run.calculation_details_title),
    ).toBeNull();
    fireEvent.click(
      screen.getByRole("button", { name: sv.salary_run.underlag_fold_title }),
    );
    expect(
      await screen.findByText(sv.salary_run.calculation_details_title),
    ).toBeTruthy();
  });
});

describe("/salary/runs/$id at the f55bc8614 pin", () => {
  const posts = () =>
    apiFetch.mock.calls.filter(([, init]) => init?.method === "POST");

  async function mountRun(
    data: unknown,
    routes: Record<string, unknown> = {},
  ): Promise<void> {
    vi.spyOn(RunRoute, "useParams").mockReturnValue({ id: "run-1" } as never);
    respondWith({ "/salary/runs/run-1": { data }, ...routes });
    await mount(RunRoute.options.component);
  }

  it("offers Beräkna om, not Till granskning, on a run whose calculation went stale", async () => {
    await mountRun(
      run({
        calculation_params: {},
        employees: [{ ...SRE, calculation_breakdown: null }],
      }),
    );
    expect(
      await screen.findByText(sv.salary_run.calculation_stale),
    ).toBeTruthy();
    expect(
      screen.getByRole("button", { name: sv.salary_run.action_recalculate }),
    ).toBeTruthy();
    expect(
      screen.queryByRole("button", { name: sv.salary_run.action_to_review }),
    ).toBeNull();
  });

  it("takes a stale run in review back to draft before it calculates", async () => {
    await mountRun(
      run({
        status: "review",
        calculation_params: {},
        employees: [{ ...SRE, calculation_breakdown: null }],
      }),
      {
        "/salary/runs/run-1/revert": { data: {} },
        "/salary/runs/run-1/calculate": { data: {} },
      },
    );
    fireEvent.click(
      await screen.findByRole("button", {
        name: sv.salary_run.action_recalculate,
      }),
    );
    await waitFor(() =>
      expect(posts().map(([path]) => path)).toEqual([
        "/salary/runs/run-1/revert",
        "/salary/runs/run-1/calculate",
      ]),
    );
  });

  it("books a run paid ahead of its day only once the dialog is confirmed, and sends that confirmation", async () => {
    await mountRun(
      run({
        status: "paid",
        payment_date: "2099-09-25",
        calculation_params: {},
      }),
      { "/salary/runs/run-1/book": { data: {} } },
    );
    fireEvent.click(
      await screen.findByRole("button", { name: sv.salary_run.action_book }),
    );
    const dialog = await screen.findByRole("dialog");
    expect(posts()).toEqual([]);
    fireEvent.click(
      within(dialog).getByRole("button", { name: sv.salary_run.action_book }),
    );
    await waitFor(() =>
      expect(posts()).toEqual([
        [
          "/salary/runs/run-1/book",
          expect.objectContaining({
            body: JSON.stringify({ confirm_payment_date_ahead: true }),
          }),
        ],
      ]),
    );
  });

  it("says a run could not be read, with a retry, and does not call it missing", async () => {
    vi.spyOn(RunRoute, "useParams").mockReturnValue({ id: "run-1" } as never);
    apiFetch.mockImplementation(async (path: string) =>
      path === "/salary/runs/run-1"
        ? json({ error: "Tillfälligt fel" }, 500)
        : json({ data: [] }),
    );
    await mount(RunRoute.options.component);
    expect(
      await screen.findByText(sv.salary_run.load_failed_title),
    ).toBeTruthy();
    expect(screen.queryByText(sv.salary_run.not_found)).toBeNull();
  });

  it("offers Betala via banken first where bank payments are on, and keeps the file away while one is live", async () => {
    const approved = run({ status: "approved", calculation_params: {} });
    await mountRun(approved, {
      "/payments/availability": { data: { available: true } },
      "/payments/orders": { data: [] },
    });
    expect(
      await screen.findByRole("button", {
        name: sv.salary_bank_payment.pay_button,
      }),
    ).toBeTruthy();
    expect(
      screen.queryByRole("button", { name: sv.salary_run.action_mark_paid }),
    ).toBeNull();
    cleanup();
    await mountRun(approved, {
      "/payments/availability": { data: { available: true } },
      "/payments/orders": {
        data: [
          {
            id: "o1",
            employee_id: "e1",
            salary_run_id: "run-1",
            status: "accepted",
            amount: 23000,
            currency: "SEK",
            requested_execution_date: "2026-09-24",
            payee_name: "Anna Andersson",
          },
        ],
      },
    });
    expect(
      await screen.findByText(sv.salary_bank_payment.section_title),
    ).toBeTruthy();
    expect(screen.queryByText("Betalfil till bank")).toBeNull();
  });
});

describe("/salary/employees/$id", () => {
  it("mounts the employee with its self-saving panels and opens the edit form", async () => {
    vi.spyOn(EmployeeRoute, "useParams").mockReturnValue({ id: "e1" } as never);
    respondWith({
      "/salary/employees/e1": { data: EMPLOYEE },
      "/salary/employees/e1/benefits": { data: [] },
      "/salary/employees/e1/recurring-lines": { data: [] },
      "/salary/employees/e1/opening-balances": { data: null },
    });
    await mount(EmployeeRoute.options.component);
    expect(await screen.findByText("Förmåner")).toBeTruthy();
    expect(screen.getByText("Återkommande lönerader")).toBeTruthy();
    expect(
      screen.getAllByText("Ingående saldon (byte av lönesystem)").length,
    ).toBeGreaterThan(0);
    fireEvent.click(screen.getAllByRole("button", { name: "Redigera" })[0]);
    expect(await screen.findByText("Redigera anställd")).toBeTruthy();
    expect(
      (screen.getByLabelText(/Clearingnummer/) as HTMLInputElement).value,
    ).toBe("8327");
  });
});

describe("/salary/runs/$id/employees/$employeeId", () => {
  function mountPayslip(status: string) {
    vi.spyOn(RunEmployeeRoute, "useParams").mockReturnValue({
      id: "run-1",
      employeeId: "e1",
    } as never);
    respondWith({
      "/salary/runs/run-1": {
        data: run({ status, calculation_params: {}, employees: undefined }),
      },
      "/salary/runs/run-1/employees/e1": { data: SRE },
    });
    return mount(RunEmployeeRoute.options.component);
  }

  it("mounts a payslip under review with the calendar and the override panel", async () => {
    await mountPayslip("review");
    expect(await screen.findByText("Tid och frånvaro")).toBeTruthy();
    expect(screen.getByText("Avancerat läge")).toBeTruthy();
  });

  it("mounts a draft payslip with the add-line action", async () => {
    await mountPayslip("draft");
    fireEvent.click(
      await screen.findByRole("button", { name: "Lägg till rad" }),
    );
    expect(
      await screen.findByRole("dialog", { name: "Lägg till rad" }),
    ).toBeTruthy();
  });
});

describe("/salary/employees", () => {
  it("opens the lazy new-employee dialog from ?new=1", async () => {
    searchParams.value = new URLSearchParams("new=1");
    respondWith({});
    await mount(EmployeesRoute.options.component);
    await waitFor(() =>
      expect(screen.getByRole("dialog", { name: "Ny anställd" })).toBeTruthy(),
    );
  });
});

describe("/salary/employees at the f55bc8614 pin", () => {
  it("shows the inactive employees only once Visa inaktiva is on", async () => {
    respondWith({
      "/salary/employees": {
        data: [
          { ...EMPLOYEE, is_active: true },
          { ...EMPLOYEE, id: "e2", first_name: "Bertil", is_active: false },
        ],
      },
    });
    await mount(EmployeesRoute.options.component);
    expect(await screen.findByText("Anna Andersson")).toBeTruthy();
    expect(apiFetch).toHaveBeenCalledWith("/salary/employees?active=false");
    expect(screen.queryByText("Bertil Andersson")).toBeNull();
    fireEvent.click(screen.getByRole("switch"));
    expect(screen.getByText("Bertil Andersson")).toBeTruthy();
    expect(screen.getByText(sv.employees.inactive_badge)).toBeTruthy();
  });

  it("shows a register whose employees are all inactive", async () => {
    respondWith({
      "/salary/employees": { data: [{ ...EMPLOYEE, is_active: false }] },
    });
    await mount(EmployeesRoute.options.component);
    expect(await screen.findByText("Anna Andersson")).toBeTruthy();
  });

  it("says a failed read instead of an empty register", async () => {
    apiFetch.mockImplementation(async () => json({ error: "x" }, 500));
    await mount(EmployeesRoute.options.component);
    expect(
      await screen.findByText(
        sv.employees.load_failed_title,
        {},
        { timeout: 4000 },
      ),
    ).toBeTruthy();
  });
});

describe("/salary/employees/$id at the f55bc8614 pin", () => {
  const PANELS = {
    "/salary/employees/e1/benefits": { data: [] },
    "/salary/employees/e1/recurring-lines": { data: [] },
    "/salary/employees/e1/opening-balances": { data: null },
  };

  function mountEmployee(
    employee: Record<string, unknown>,
    patch?: (body: Record<string, unknown>) => Response,
  ) {
    vi.spyOn(EmployeeRoute, "useParams").mockReturnValue({ id: "e1" } as never);
    respondWith({ "/salary/employees/e1": { data: employee }, ...PANELS });
    const reads = apiFetch.getMockImplementation();
    apiFetch.mockImplementation(
      async (path: string, init?: { method?: string; body?: string }) =>
        init?.method === "PATCH" && patch
          ? patch(JSON.parse(init.body ?? "{}"))
          : reads?.(path, init),
    );
    return mount(EmployeeRoute.options.component);
  }

  it("tells a missing employee from one that could not be read", async () => {
    vi.spyOn(EmployeeRoute, "useParams").mockReturnValue({ id: "e1" } as never);
    apiFetch.mockImplementation(async () => json({ error: "x" }, 404));
    await mount(EmployeeRoute.options.component);
    expect(
      await screen.findByText(sv.salary_employee.detail_not_found),
    ).toBeTruthy();
    cleanup();
    apiFetch.mockImplementation(async () => json({ error: "x" }, 500));
    await mount(EmployeeRoute.options.component);
    expect(
      await screen.findByText(sv.salary_employee.detail_load_failed),
    ).toBeTruthy();
  });

  it("brings a deactivated employee back with a PATCH of the flag alone", async () => {
    const patch = vi.fn((body: Record<string, unknown>) =>
      json({ data: { ...EMPLOYEE, ...body } }),
    );
    await mountEmployee({ ...EMPLOYEE, is_active: false }, patch);
    fireEvent.click(
      (
        await screen.findAllByRole("button", {
          name: sv.salary_employee.detail_reactivate,
        })
      )[0],
    );
    await waitFor(() =>
      expect(patch).toHaveBeenCalledWith({ is_active: true }),
    );
    expect(
      (
        await screen.findAllByRole("button", {
          name: sv.salary_employee.detail_deactivate,
        })
      ).length,
    ).toBeGreaterThan(0);
  });

  it("holds a changed sysselsättningsgrad under sammalöneregeln until the kollektivavtal is confirmed", async () => {
    const patch = vi.fn((body: Record<string, unknown>) =>
      json({ data: { ...EMPLOYEE, ...body } }),
    );
    await mountEmployee(
      {
        ...EMPLOYEE,
        is_active: true,
        vacation_rule: "sammaloneregeln",
        semestertillagg_rate: 0.008,
      },
      patch,
    );
    fireEvent.click(
      (await screen.findAllByRole("button", { name: "Redigera" }))[0],
    );
    const degree = await screen.findByLabelText(
      sv.salary_employee.form_employment_degree,
    );
    const form = degree.closest("form") as HTMLFormElement;
    fireEvent.change(degree, { target: { value: "50" } });
    const confirm = await screen.findByRole("checkbox", {
      name: sv.salary_employee.form_sammaloneregeln_kollektivavtal_confirm,
    });
    fireEvent.submit(form);
    expect(patch).not.toHaveBeenCalled();
    fireEvent.click(confirm);
    fireEvent.submit(form);
    await waitFor(() => expect(patch).toHaveBeenCalledTimes(1));
    expect(patch.mock.calls[0][0]).toMatchObject({
      employment_degree: 50,
      vacation_rule: "sammaloneregeln",
      semestertillagg_rate: 0.008,
      sammaloneregeln_kollektivavtal_confirmed: true,
    });
  });
});

describe("/salary/runs/$id/employees/$employeeId at the f55bc8614 pin", () => {
  function mountPayslip(
    sre: Record<string, unknown>,
    routes: Record<string, unknown> = {},
  ) {
    vi.spyOn(RunEmployeeRoute, "useParams").mockReturnValue({
      id: "run-1",
      employeeId: "e1",
    } as never);
    respondWith({
      "/salary/runs/run-1": {
        data: run({ calculation_params: {}, employees: undefined }),
      },
      "/salary/runs/run-1/employees/e1": { data: { ...SRE, ...sre } },
      ...routes,
    });
    return mount(RunEmployeeRoute.options.component);
  }

  function line(overrides: Record<string, unknown>) {
    return {
      id: "l1",
      item_type: "bonus",
      description: "Bonus",
      quantity: null,
      amount: 1000,
      sort_order: 0,
      ...overrides,
    };
  }

  it("orders the lines as the payslip prints them, with a text row's figures blank", async () => {
    await mountPayslip({
      line_items: [
        line({ id: "l3", description: "Bonus", sort_order: 1 }),
        line({
          id: "l2",
          item_type: "text",
          description: "Avtal 2026",
          amount: 0,
          sort_order: 5,
        }),
        line({
          id: "l1",
          item_type: "monthly_salary",
          description: "Månadslön",
          amount: 30000,
          sort_order: 9,
        }),
      ],
    });
    const text = await screen.findByText("Avtal 2026");
    const rows = Array.from(
      (text.closest("tbody") as HTMLElement).querySelectorAll("tr"),
    );
    expect(rows.map((r) => r.children[1].textContent)).toEqual([
      "Månadslön",
      "Avtal 2026",
      "Bonus",
    ]);
    expect(rows[1].children[2].textContent).toBe("");
    expect(rows[1].children[3].textContent).toBe("");
  });

  it("leaves a row the calculation derived without a remove button", async () => {
    await mountPayslip({
      line_items: [
        line({ id: "l1", description: "Bonus" }),
        line({
          id: "l2",
          description: "Semestertillägg",
          calculation_source: "vacation_pay",
        }),
      ],
    });
    await screen.findByText("Semestertillägg");
    expect(
      screen.getAllByRole("button", {
        name: sv.salary_run_employee.remove_line_aria,
      }),
    ).toHaveLength(1);
  });

  it("ignores an avgifter override on an F-skatt payee, as the booking does", async () => {
    await mountPayslip({
      avgifter_amount: 0,
      avgifter_amount_override: 500,
      employee: { ...EMPLOYEE, f_skatt_status: "f_skatt" },
    });
    await screen.findByText(sv.salary_run_employee.avgifter);
    expect(
      screen.queryByText(sv.salary_run_employee.adjusted_badge),
    ).toBeNull();
  });

  it("tells a run that is gone from an employee who is not in it", async () => {
    vi.spyOn(RunEmployeeRoute, "useParams").mockReturnValue({
      id: "run-1",
      employeeId: "e1",
    } as never);
    respondWith({});
    await mount(RunEmployeeRoute.options.component);
    expect(await screen.findByText(sv.salary_run.not_found)).toBeTruthy();
    cleanup();
    respondWith({ "/salary/runs/run-1": { data: run() } });
    await mount(RunEmployeeRoute.options.component);
    expect(
      await screen.findByText(sv.salary_run_employee.employee_not_in_run),
    ).toBeTruthy();
  });

  it("saves an hourly employee's total hours once the calendar has none", async () => {
    await mountPayslip(
      {
        salary_type: "hourly",
        hours_worked: 0,
        employee: { ...EMPLOYEE, salary_type: "hourly", hourly_rate: 200 },
      },
      {
        "/salary/employees/e1/absence": { data: [] },
        "/salary/employees/e1/worked-hours": { data: [] },
      },
    );
    const input = (await screen.findByLabelText(
      sv.salary_run_employee.total_hours_label,
    )) as HTMLInputElement;
    await waitFor(() => expect(input.disabled).toBe(false));
    fireEvent.change(input, { target: { value: "120.5" } });
    fireEvent.submit(input.closest("form") as HTMLFormElement);
    await waitFor(() =>
      expect(apiFetch).toHaveBeenCalledWith(
        "/salary/runs/run-1/employees/e1",
        expect.objectContaining({
          method: "PATCH",
          body: JSON.stringify({ hours_worked: 120.5 }),
        }),
      ),
    );
  });
});

describe("OpeningBalancesPanel at the f55bc8614 pin", () => {
  const PATH = "/salary/employees/e1/opening-balances";
  const STORED = {
    cutover_date: "2026-04-01",
    ytd_gross: 90000,
    ytd_tax: 21000,
    ytd_net: 69000,
    vacation_paid_days_remaining: 12,
    vacation_days_taken_this_year: 3,
    vacation_saved_days_by_year: {},
    opening_semester_liability: 0,
    opening_semester_liability_avgifter: 0,
    karens_periods_adjustment: 0,
  };
  const Panel = () => <OpeningBalancesPanel employeeId="e1" canWrite />;
  const runLink = () =>
    screen
      .getByRole("link", {
        name: sv.salary_employee.opening_balances_locked_open_run,
      })
      .getAttribute("href");

  it("explains the lock instead of offering the form when nothing is stored", async () => {
    respondWith({
      [PATH]: { data: null, locked: true, locked_by_run_id: "run-9" },
    });
    await mount(Panel);
    expect(
      await screen.findByText(sv.salary_employee.opening_balances_locked_none, {
        exact: false,
      }),
    ).toBeTruthy();
    expect(runLink()).toBe("/salary/runs/run-9");
    expect(
      screen.queryByRole("button", {
        name: sv.salary_employee.opening_balances_show,
      }),
    ).toBeNull();
  });

  it("shows stored balances read-only with a link to the locking run", async () => {
    respondWith({
      [PATH]: { data: STORED, locked: true, locked_by_run_id: "run-9" },
    });
    await mount(Panel);
    expect(
      await screen.findByText(
        sv.salary_employee.opening_balances_locked_notice,
        { exact: false },
      ),
    ).toBeTruthy();
    expect(runLink()).toBe("/salary/runs/run-9");
    const gross = screen.getByLabelText(
      sv.salary_employee.opening_balances_ytd_gross,
    ) as HTMLInputElement;
    expect(gross.value).toBe("90000");
    expect(gross.disabled).toBe(true);
  });

  it.each([
    ["an error response", async () => json({ error: "x" }, 500)],
    [
      "a network failure",
      async () => {
        throw new TypeError("Failed to fetch");
      },
    ],
  ])("offers a retry, never the empty form, after %s", async (_name, fail) => {
    apiFetch.mockImplementation(fail);
    await mount(Panel);
    const retry = await screen.findByRole("button", {
      name: sv.common.retry,
    });
    expect(
      screen.queryByRole("button", {
        name: sv.salary_employee.opening_balances_show,
      }),
    ).toBeNull();
    respondWith({ [PATH]: { data: STORED, locked: false } });
    fireEvent.click(retry);
    expect(
      await screen.findByLabelText(
        sv.salary_employee.opening_balances_ytd_gross,
      ),
    ).toHaveProperty("value", "90000");
  });
});
