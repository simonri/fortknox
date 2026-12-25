// @vitest-environment jsdom
import { QueryClientProvider } from "@tanstack/react-query";
import { createRouter } from "@tanstack/react-router";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import type { ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Toaster } from "@/components/ui/toaster";
import sv from "@/messages/sv.json";
import { makeQueryClient } from "@/providers/react-query";
import { Route } from "@/routes/_app/deadlines";
import { routeTree } from "@/routeTree.gen";
import type { Deadline } from "@/types";

/**
 * tax.web.01 (no Accounted test renders the page): Viktiga datum against the API: its one attention line in order of
 * weight, a failed load, and each change's request and the sentence that answers it. The list and the form have
 * their own files; here they are the handles the page gives them.
 */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
vi.mock("@/contexts/CompanyContext", () => ({
  useCompany: () => ({ company: { id: "c1" }, role: "owner" }),
}));
vi.mock("@/lib/hooks/use-can-write", () => ({
  useCanWrite: () => ({ canWrite: true }),
}));
vi.mock("@/lib/reference-data/hooks", () => ({
  useCustomers: () => ({ customers: [] }),
}));
const settings = vi.hoisted(() => ({ value: null as object | null }));
vi.mock("@/components/settings/useSettings", () => ({
  useCompanySettings: () => ({ settings: settings.value }),
}));
vi.mock("@tanstack/react-router", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@tanstack/react-router")>()),
  Link: ({ to, children }: { to: string; children: ReactNode }) => (
    <a href={to}>{children}</a>
  ),
}));
vi.mock("@/components/deadlines/DeadlineList", () => ({
  DeadlineList: ({
    deadlines,
    onDeadlineToggle,
    onDeadlineEdit,
  }: {
    deadlines: Deadline[];
    onDeadlineToggle: (d: Deadline) => void;
    onDeadlineEdit: (d: Deadline) => void;
  }) => (
    <ul>
      {deadlines.map((d) => (
        <li key={d.id}>
          {d.title}
          <button type="button" onClick={() => onDeadlineToggle(d)}>
            bocka
          </button>
          <button type="button" onClick={() => onDeadlineEdit(d)}>
            ändra
          </button>
        </li>
      ))}
    </ul>
  ),
}));
const VALUES = { title: "Styrelsemöte", due_date: "2026-12-03" };
vi.mock("@/components/deadlines/DeadlineForm", () => ({
  DeadlineForm: ({
    open,
    onSubmit,
    onDelete,
    initialData,
  }: {
    open: boolean;
    onSubmit: (values: object) => void;
    onDelete?: (d: Partial<Deadline>) => void;
    initialData?: Partial<Deadline>;
  }) =>
    open ? (
      <div data-testid="form">
        <button type="button" onClick={() => onSubmit(VALUES)}>
          spara
        </button>
        <button type="button" onClick={() => onDelete?.(initialData ?? {})}>
          ta bort
        </button>
      </div>
    ) : null,
}));

const MOMS = {
  id: "d1",
  title: "Moms november",
  source: "system",
  is_completed: false,
};
const OVERDUE = [
  {
    due_date: "2026-01-01",
    total: 200,
    total_sek: null,
    remaining_amount: 150,
    currency: "SEK",
  },
  {
    due_date: "2026-01-02",
    total: 10,
    total_sek: null,
    remaining_amount: 10,
    currency: "EUR",
  },
];

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });

let page: { deadlines: object[]; overdue_invoices: object[] };
let answers: Record<string, () => Response | Promise<Response>>;

beforeEach(() => {
  page = { deadlines: [MOMS], overdue_invoices: [] };
  answers = { "GET /deadlines/page": () => json({ data: page }) };
  settings.value = null;
  apiFetch.mockReset();
  apiFetch.mockImplementation(
    async (path: string, init?: { method?: string }) => {
      const answer = answers[`${init?.method ?? "GET"} ${path}`];
      if (!answer) throw new Error(`unexpected ${path}`);
      return answer();
    },
  );
});
afterEach(async () => {
  // The toast store outlives a render: dismiss what a case left behind.
  for (const close of document.querySelectorAll<HTMLElement>("[toast-close]"))
    fireEvent.click(close);
  cleanup();
});

async function show() {
  const Page = Route.options.component as React.ComponentType & {
    preload?: () => Promise<unknown>;
  };
  await Page.preload?.();
  await act(async () => {
    render(
      <QueryClientProvider client={makeQueryClient()}>
        <IntlProvider locale="sv" messages={sv}>
          <Page />
          <Toaster />
        </IntlProvider>
      </QueryClientProvider>,
    );
  });
}

const sent = (method: string, path: string) =>
  apiFetch.mock.calls
    .filter(([p, init]) => p === path && (init?.method ?? "GET") === method)
    .map(([, init]) => (init?.body ? JSON.parse(init.body) : undefined));
const click = async (name: string) =>
  act(async () => {
    fireEvent.click(screen.getByRole("button", { name }));
  });

describe("/deadlines", () => {
  it("is a route with the loading silhouette while it loads", () => {
    expect(createRouter({ routeTree }).routesByPath["/deadlines"]).toBeTruthy();
    const Pending = Route.options.pendingComponent as React.ComponentType;
    const { container } = render(<Pending />);
    expect(container.querySelectorAll(".shadow-raised")).toHaveLength(5);
  });

  it("lists the deadlines with no attention line when nothing is wrong", async () => {
    await show();
    expect(screen.getByText("Moms november")).toBeTruthy();
    expect(screen.queryByText(/Skattedeadlines saknas/)).toBeNull();
    expect(screen.queryByText(/förfallna fakturor/)).toBeNull();
  });

  it("sums the overdue invoices in SEK and counts the ones without a SEK amount", async () => {
    page.overdue_invoices = OVERDUE;
    await show();
    const line = screen.getByText(/2 förfallna fakturor/);
    expect(line.textContent?.replace(/\s/g, " ")).toContain("150");
    expect(line.textContent).toContain("(+1 i utländsk valuta).");
    expect(
      screen
        .getByRole("link", { name: "Visa fakturorna" })
        .getAttribute("href"),
    ).toBe("/invoices?status=overdue");
  });

  it("asks for the EU setting before the overdue invoices when the books show EU trade", async () => {
    page.overdue_invoices = OVERDUE;
    settings.value = {
      vat_registered: true,
      moms_period: "yearly",
      vat_has_eu_trade: false,
    };
    answers["GET /settings/eu-trade-signal"] = () =>
      json({ data: { has_eu_purchases: true, has_eu_sales: false } });
    await show();
    expect(
      await screen.findByRole("link", { name: "Öppna momsinställningarna" }),
    ).toBeTruthy();
    expect(screen.queryByText(/förfallna fakturor/)).toBeNull();
  });

  it("generates missing tax deadlines and points at the settings when none came", async () => {
    page = { deadlines: [], overdue_invoices: OVERDUE };
    answers["POST /tax-deadlines/generate"] = () => json({ created: 0 });
    await show();
    expect(screen.getByText(/Skattedeadlines saknas/)).toBeTruthy();
    await click("Generera nu");
    expect(screen.getByText(/Inga deadlines skapades/)).toBeTruthy();
    expect(
      screen
        .getByRole("link", { name: "Öppna skatteinställningar" })
        .getAttribute("href"),
    ).toBe("/settings/tax");
  });

  it("says a failed first load in the page and retries it", async () => {
    answers["GET /deadlines/page"] = () => json({ error: "nej" }, 500);
    await show();
    expect(screen.getByText("Kunde inte ladda deadlines")).toBeTruthy();
    answers["GET /deadlines/page"] = () => json({ data: page });
    await click("Försök igen");
    expect(await screen.findByText("Moms november")).toBeTruthy();
  });

  it("marks a deadline done and undoes it by the state, not a toggle", async () => {
    answers["POST /deadlines/d1/complete"] = () => json({ data: {} });
    await show();
    await click("bocka");
    expect(
      await screen.findByText('"Moms november" markerad som klar'),
    ).toBeTruthy();
    await click("Ångra");
    await waitFor(() =>
      expect(sent("POST", "/deadlines/d1/complete")).toEqual([
        { is_completed: true },
        { is_completed: false },
      ]),
    );
    expect(
      await screen.findByText('"Moms november" markerad som ej klar'),
    ).toBeTruthy();
  });

  it("keeps the form open with the route's own reason when a create is refused", async () => {
    answers["POST /deadlines"] = () =>
      json({ error: { code: "X", message: "Datumet är låst" } }, 400);
    await show();
    await click("Ny deadline");
    await click("spara");
    expect(await screen.findByText("Kunde inte skapa deadline")).toBeTruthy();
    expect(screen.getByText("Datumet är låst")).toBeTruthy();
    expect(screen.getByTestId("form")).toBeTruthy();

    answers["POST /deadlines"] = () => json({ data: {} });
    await click("spara");
    expect(sent("POST", "/deadlines")).toEqual([VALUES, VALUES]);
    await waitFor(() => expect(screen.queryByTestId("form")).toBeNull());
  });

  it("edits and deletes the row it opened, and points at the connection when offline", async () => {
    answers["PUT /deadlines/d1"] = () => json({ data: {} });
    answers["DELETE /deadlines/d1"] = () => {
      throw new Error("offline");
    };
    await show();
    await click("ändra");
    await click("ta bort");
    expect(await screen.findByText("Kunde inte ta bort deadline")).toBeTruthy();
    expect(
      screen.getByText("Kontrollera din anslutning och försök igen."),
    ).toBeTruthy();
    await click("spara");
    expect(sent("PUT", "/deadlines/d1")).toEqual([VALUES]);
    await waitFor(() => expect(screen.queryByTestId("form")).toBeNull());
  });
});
