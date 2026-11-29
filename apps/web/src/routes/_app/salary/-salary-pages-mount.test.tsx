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
} from "@testing-library/react";
import type { ReactNode } from "react";
import { Suspense } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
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
    expect(await screen.findByText("Betalfil till bank")).toBeTruthy();
    expect(
      await screen.findByText("Inbetalning till Skattekontot"),
    ).toBeTruthy();
    expect(
      await screen.findAllByText("Arbetsgivardeklaration (AGI)"),
    ).not.toHaveLength(0);
    expect(
      screen.getByText(sv.salary_run.calculation_details_title),
    ).toBeTruthy();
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
