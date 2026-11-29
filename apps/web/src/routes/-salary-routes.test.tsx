// @vitest-environment jsdom
import { QueryClientProvider } from "@tanstack/react-query";
import { createRouter, type RouteComponent } from "@tanstack/react-router";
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
import { afterEach, describe, expect, it, vi } from "vitest";
import { ListPageSkeleton } from "@/components/common/ListPageSkeleton";
import sv from "@/messages/sv.json";
import { makeQueryClient } from "@/providers/react-query";
import { Route as EmployeesRoute } from "@/routes/_app/salary/employees/index";
import { Route as SalaryRoute } from "@/routes/_app/salary/index";
import { Route as RunRoute } from "@/routes/_app/salary/runs/$id/index";
import { Route as PayslipRoute } from "@/routes/payslip/$token";
import { routeTree } from "@/routeTree.gen";

/**
 * salary.web.01 (no Accounted test renders these pages): the routes exist with their loading.tsx skeletons as
 * pendingComponents, the Löner landing reads the run list through the API and opens the run a 409 names, and the
 * public payslip page renders each branch the server component had from GET /payslip/{token}.
 */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));

const push = vi.hoisted(() => vi.fn());
vi.mock("@/lib/navigation/app-router", () => ({
  useAppRouter: () => ({ push, replace: vi.fn(), refresh: vi.fn() }),
}));
vi.mock("@/lib/navigation/use-search-params", () => ({
  useSearchParams: () => new URLSearchParams(),
  usePathname: () => "/salary",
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

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status });
}

async function renderPage(
  Page: RouteComponent & { preload?: () => Promise<void> | undefined },
) {
  await Page.preload?.();
  return render(
    <QueryClientProvider client={makeQueryClient()}>
      <IntlProvider
        locale="sv"
        messages={sv}
        onError={() => {}}
        timeZone="Europe/Stockholm"
      >
        <Suspense>
          <Page />
        </Suspense>
      </IntlProvider>
    </QueryClientProvider>,
  );
}

afterEach(() => {
  cleanup();
  apiFetch.mockReset();
  push.mockReset();
  vi.restoreAllMocks();
});

describe("salary routes", () => {
  it("are routed, each loading.tsx as its route's pendingComponent", () => {
    const router = createRouter({ routeTree });
    const paths = Object.keys(router.routesByPath);
    for (const path of [
      "/salary",
      "/salary/employees",
      "/salary/employees/$id",
      "/salary/runs/$id",
      "/salary/runs/$id/employees/$employeeId",
      "/payslip/$token",
    ]) {
      expect(paths).toContain(path);
    }
    expect(EmployeesRoute.options.pendingComponent).toBe(ListPageSkeleton);
    expect(SalaryRoute.options.pendingComponent).toBeDefined();
    expect(RunRoute.options.pendingComponent).toBeDefined();
    expect(PayslipRoute.options.pendingComponent).toBeDefined();
  });
});

describe("/salary", () => {
  const RUN = {
    id: "run-1",
    period_year: 2026,
    period_month: 9,
    status: "draft",
    payment_date: "2026-09-25",
    total_gross: 30000,
    total_net: 23000,
    employee_count: [{ count: 2 }],
  };

  it("lists the runs and names the month the start button creates", async () => {
    apiFetch.mockImplementation(async (path: string) =>
      path === "/salary/runs"
        ? json({ data: [RUN] })
        : json({ data: [{ id: "e1" }] }),
    );
    const Page = SalaryRoute.options.component;
    if (!Page) throw new Error("no component");
    await renderPage(Page);
    expect(await screen.findByText("2026-09")).toBeTruthy();
    expect(screen.getByText("2")).toBeTruthy();
    expect(screen.getByRole("button", { name: /2026-10/ })).toBeTruthy();
  });

  it("opens the run that already exists when the create answers 409", async () => {
    apiFetch.mockImplementation(
      async (path: string, init?: { method?: string; body?: string }) => {
        if (path === "/salary/runs" && init?.method === "POST") {
          expect(JSON.parse(init.body ?? "{}")).toEqual({
            period_year: 2026,
            period_month: 10,
          });
          return json(
            { error: { code: "CONFLICT", details: { existingId: "run-9" } } },
            409,
          );
        }
        return path === "/salary/runs"
          ? json({ data: [RUN] })
          : json({ data: [{ id: "e1" }] });
      },
    );
    const Page = SalaryRoute.options.component;
    if (!Page) throw new Error("no component");
    await renderPage(Page);
    fireEvent.click(await screen.findByRole("button", { name: /2026-10/ }));
    await waitFor(() =>
      expect(push).toHaveBeenCalledWith("/salary/runs/run-9"),
    );
  });
});

describe("/payslip/$token", () => {
  async function renderPayslip(body: unknown, status = 200) {
    vi.spyOn(PayslipRoute, "useParams").mockReturnValue({
      token: "tok",
    } as never);
    apiFetch.mockImplementation(async () => json(body, status));
    const Page = PayslipRoute.options.component;
    if (!Page) throw new Error("no component");
    return renderPage(Page);
  }

  it.each([
    ["expired", "Länken har gått ut"],
    ["revoked", "Länken har ersatts"],
    ["not_found", "Länken är ogiltig."],
    ["unavailable", "Underlaget kunde inte hämtas."],
  ])("renders the %s shell", async (status, text) => {
    await renderPayslip({ data: { status } });
    expect(await screen.findByText(new RegExp(text))).toBeTruthy();
  });

  it("says the underlag could not be read when the request itself fails", async () => {
    await renderPayslip("Too many requests", 429);
    expect(
      await screen.findByText(/Underlaget kunde inte hämtas/),
    ).toBeTruthy();
  });

  it("shows the payslip with the effective tax and net, and links the PDF on the API", async () => {
    await renderPayslip({
      data: {
        status: "ok",
        company_name: "Bolaget AB",
        period_year: 2026,
        period_month: 6,
        payment_date: "2026-06-25",
        gross_salary: 30000,
        tax_withheld: 7000,
        tax_withheld_override: 6500,
        net_salary: 23000,
        employee: { first_name: "Anna", last_name: "Andersson" },
      },
    });
    expect(await screen.findByText("Lönespecifikation juni 2026")).toBeTruthy();
    expect(screen.getByText("Bolaget AB")).toBeTruthy();
    expect(screen.getByText("Anna Andersson")).toBeTruthy();
    const text = document.body.textContent ?? "";
    // Override 6 500 replaces the 7 000 withheld, so the net grows by the 500.
    expect(text.replace(/\s/g, "")).toContain("−6500kr");
    expect(text.replace(/\s/g, "")).toContain("23500kr");
    expect(apiFetch).toHaveBeenCalledWith("/payslip/tok", {
      cache: "no-store",
    });
    const link = screen.getByRole("link", { name: /Ladda ner PDF/ });
    expect(link.getAttribute("href")).toMatch(/\/payslip\/tok\/pdf$/);
  });
});
