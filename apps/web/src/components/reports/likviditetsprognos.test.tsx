// @vitest-environment jsdom
import { TooltipProvider } from "@fortknox/ui/components/tooltip-provider";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import type { ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type {
  CashFlow,
  CashForecast,
  ForecastWeek,
} from "@/lib/forecast/types";
import sv from "@/messages/sv.json";
import {
  type LikviditetsprognosData,
  LikviditetsprognosView,
} from "./LikviditetsprognosView";

/**
 * The Likviditetsprognos page and its row dialog (Accounted tests only the view model, lib/forecast/report-view.test.ts),
 * over the network answered here.
 */

const viewer = vi.hoisted(() => ({ canWrite: true }));
const toast = vi.hoisted(() => vi.fn());
vi.mock("@/lib/hooks/use-can-write", () => ({ useCanWrite: () => viewer }));
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast }),
}));
vi.mock("@/contexts/CompanyContext", () => ({
  useCompany: () => ({ company: { id: "c1" } }),
}));
vi.mock("@/components/auth/HrefLink", () => ({
  Link: ({ href, children }: { href: string; children: ReactNode }) => (
    <a href={href}>{children}</a>
  ),
}));
vi.mock("@fortknox/ui/components/page-header", () => ({
  PageHeader: ({
    title,
    action,
    parent,
  }: {
    title: ReactNode;
    action?: ReactNode;
    parent?: { label: string; href: string };
  }) => (
    <header>
      <a href={parent?.href}>{parent?.label}</a>
      {title}
      {action}
    </header>
  ),
}));
vi.mock("recharts", () => {
  const Pass = ({ children }: { children?: ReactNode }) => (
    <div>{children}</div>
  );
  const Nothing = () => null;
  return {
    ResponsiveContainer: Pass,
    ComposedChart: Pass,
    Bar: Nothing,
    CartesianGrid: Nothing,
    Legend: Nothing,
    Line: Nothing,
    Tooltip: Nothing,
    XAxis: Nothing,
    YAxis: Nothing,
    ReferenceLine: ({ y }: { y: number }) => <i data-testid="line">{y}</i>,
  };
});

const flow = (over: Partial<CashFlow>): CashFlow => ({
  date: "2026-03-04",
  direction: "in",
  amount: 1000,
  kind: "known",
  source: "customer_invoice",
  estimate: false,
  counterparty: "Kund AB",
  reference: "1001",
  ref: { type: "invoice", id: "i1" },
  confidence: null,
  ...over,
});
const week = (over: Partial<ForecastWeek>): ForecastWeek => ({
  iso_week: "2026-W10",
  start: "2026-03-02",
  end: "2026-03-08",
  opening: 5000,
  inflow: 1000,
  outflow: 0,
  closing: 6000,
  min_closing: 5000,
  lowest: false,
  ...over,
});
// 14 days and 7000 out: a month's outgoing payments, the default warning line, is 15208 kr.
const FORECAST: CashForecast = {
  currency: "SEK",
  today: "2026-03-02",
  horizon: { start: "2026-03-02", end: "2026-03-15", weeks: 2 },
  opening: {
    amount: 5000,
    source: "bank",
    as_of: "2026-03-01T08:00:00Z",
    age_days: 1,
    accounts: [],
  },
  days: [],
  weeks: [
    week({}),
    week({
      iso_week: "2026-W11",
      start: "2026-03-09",
      end: "2026-03-15",
      opening: 6000,
      inflow: 0,
      outflow: 7000,
      closing: -1000,
      min_closing: -1000,
      lowest: true,
    }),
  ],
  lowest: { date: "2026-03-10", closing: -1000, iso_week: "2026-W11" },
  closing: -1000,
  flows: [
    flow({}),
    flow({
      date: "2026-03-10",
      direction: "out",
      amount: 6000,
      source: "vat",
      estimate: true,
      counterparty: null,
      reference: "2026-02",
      ref: { type: "vat_period", id: "2026-02" },
    }),
    flow({
      date: "2026-03-11",
      direction: "out",
      amount: 1000,
      kind: "forecast",
      source: "forecast_row",
      counterparty: null,
      reference: "Hyra",
      ref: { type: "cash_forecast_row", id: "r1" },
    }),
  ],
  overdue: {
    receivables: {
      total: 900,
      invoices: Array.from({ length: 9 }, (_, i) => ({
        invoice_id: `o${i}`,
        invoice_number: `90${i}`,
        customer_name: `Sen kund ${i}`,
        due_date: "2026-02-20",
        days_overdue: 10,
        amount: 100,
      })),
    },
    payables: { total: 0, invoices: [] },
  },
  complete: false,
  caveats: [
    { code: "SOURCE_UNAVAILABLE", message_sv: "Lönen saknas.", message_en: "" },
    { code: "ESTIMATE", message_sv: "Momsen är uppskattad.", message_en: "" },
  ],
};
const PAST = {
  cash_forecast_row_id: "p1",
  expected_date: "2026-02-20",
  amount: 700,
  direction: "out",
  category: "rent",
  note: null,
  external_source: "boom",
} as LikviditetsprognosData["past_rows"][number];

let answers: Record<string, unknown>;
let calls: { key: string; body: unknown }[];
const LOAD = "GET /reports/cash-forecast";
const REFUSED = { error: { code: "X", message: "Det gick inte alls." } };

beforeEach(() => {
  viewer.canWrite = true;
  window.localStorage.clear();
  calls = [];
  answers = { [LOAD]: { data: { forecast: FORECAST, past_rows: [PAST] } } };
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      const key = `${request.method} ${new URL(request.url).pathname}`;
      const raw = await request.text();
      calls.push({ key, body: raw ? JSON.parse(raw) : null });
      const answer = answers[key] as { error?: unknown } | undefined;
      return new Response(JSON.stringify(answer ?? REFUSED), {
        status: !answer || answer.error ? 400 : 200,
      });
    }),
  );
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

const plain = (text: string | null | undefined) =>
  (text ?? "").replace(/\s/g, " ").replace(/−/g, "-");
const text = () => plain(document.body.textContent);
const button = (name: string) =>
  screen.getByRole("button", { name }) as HTMLButtonElement;
const count = (key: string) => calls.filter((c) => c.key === key).length;
const line = () => screen.getAllByTestId("line").at(-1)?.textContent;
const show = async () => {
  render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <TooltipProvider>
        <LikviditetsprognosView />
      </TooltipProvider>
    </IntlProvider>,
  );
  await waitFor(() => expect(count(LOAD)).toBe(1));
  await waitFor(() => expect(document.querySelector("[aria-busy]")).toBeNull());
};
const weekRows = () =>
  [...document.querySelectorAll("tbody tr")].map((r) =>
    [...r.children].map((c) => plain(c.textContent)).join("|"),
  );

describe("LikviditetsprognosView", () => {
  it("shows the opening, the lowest point and where the horizon ends", async () => {
    await show();
    expect(text()).toContain("Enligt banken 2026-03-01");
    expect(text()).toContain("2026-03-10, vecka 11");
    expect(text()).toContain("Om 2 veckor");
    expect(weekRows()).toEqual([
      "v. 10Under gränsen|2026-03-02 - 2026-03-08|5 000|1 000||6 000",
      "v. 11Lägst|2026-03-09 - 2026-03-15|6 000||7 000|-1 000",
    ]);
  });

  it("opens a week to its flows, each with its sign, its mark and the way to its source", async () => {
    await show();
    fireEvent.click(button("Visa poster för vecka 10"));
    expect(
      screen.getByRole("link", { name: "Kund AB" }).getAttribute("href"),
    ).toBe("/invoices/i1");
    fireEvent.click(button("Visa poster för vecka 10"));
    expect(screen.queryByRole("link", { name: "Kund AB" })).toBeNull();
    fireEvent.click(button("Visa poster för vecka 11"));
    const flows = [...document.querySelectorAll("tbody li")].map((li) =>
      plain(li.textContent),
    );
    expect(flows[0]).toContain("Moms · 2026-02Uppskattning-6 000,00");
    expect(flows[1]).toContain("Prognosrad · HyraPrognos-1 000,00");
    expect(
      screen.getByRole("link", { name: "Moms" }).getAttribute("href"),
    ).toBe("/skattekonto");
  });

  it("warns under the default line until the viewer sets one, remembered per company in this browser", async () => {
    await show();
    expect(line()).toBe("15208");
    expect(text()).toContain("Saldot väntas gå under varningsgränsen");
    const input = screen.getByLabelText("Varningsgräns");
    fireEvent.change(input, { target: { value: "-5" } });
    fireEvent.blur(input);
    expect(line()).toBe("15208");
    fireEvent.change(input, { target: { value: "2 000" } });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(line()).toBe("2000");
    expect(text()).toContain("vecka 11.");
    expect(
      window.localStorage.getItem("Accounted:cash-forecast-threshold:c1"),
    ).toBe("2000");
    cleanup();
    calls = [];
    await show();
    expect(line()).toBe("2000");
    fireEvent.change(screen.getByLabelText("Varningsgräns"), {
      target: { value: "" },
    });
    fireEvent.blur(screen.getByLabelText("Varningsgräns"));
    expect(line()).toBe("15208");
    expect(window.localStorage.length).toBe(0);
  });

  it("gives the unread source the attention line only when no breach has it", async () => {
    const calm = {
      ...FORECAST,
      weeks: [week({ outflow: 0 })],
      flows: [],
    };
    await show();
    expect(text().match(/Lönen saknas\./g)?.length).toBe(1);
    expect(text().indexOf("Lönen saknas.")).toBeGreaterThan(
      text().indexOf("Att veta om prognosen"),
    );
    cleanup();
    calls = [];
    answers[LOAD] = { data: { forecast: calm, past_rows: [] } };
    await show();
    expect(text().match(/Lönen saknas\./g)?.length).toBe(1);
    expect(text().indexOf("Lönen saknas.")).toBeLessThan(
      text().indexOf("Saldo per vecka"),
    );
  });

  it("lists eight overdue invoices and counts the rest", async () => {
    await show();
    expect(
      screen.getByRole("link", { name: "Sen kund 7" }).getAttribute("href"),
    ).toBe("/invoices/o7");
    expect(screen.queryByText("Sen kund 8")).toBeNull();
    expect(text()).toContain("och 1 till");
    expect(text()).not.toContain("Leverantörsfakturor");
  });

  it("strikes a past row once confirmed, and reads the forecast again", async () => {
    answers["POST /reports/cash-forecast/rows/p1/cancel"] = { data: {} };
    await show();
    expect(text()).toContain("2026-02-20Hyra · boom-700,00");
    fireEvent.click(button("Stryk prognosraden"));
    await waitFor(() => expect(text()).toContain("Stryka prognosraden?"));
    expect(calls.length).toBe(1);
    fireEvent.click(button("Stryk"));
    await waitFor(() => expect(count(LOAD)).toBe(2));
    expect(count("POST /reports/cash-forecast/rows/p1/cancel")).toBe(1);
  });

  it("says why a row was not struck, and keeps the forecast", async () => {
    await show();
    fireEvent.click(button("Stryk prognosraden"));
    fireEvent.click(await screen.findByRole("button", { name: "Stryk" }));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith({
        title: "Kunde inte stryka prognosraden",
        description: "Det gick inte alls.",
        variant: "destructive",
      }),
    );
    expect(count(LOAD)).toBe(1);
  });

  it("offers a failed load again, and keeps the last forecast when a refresh fails", async () => {
    const loaded = answers[LOAD];
    answers[LOAD] = REFUSED;
    await show();
    await waitFor(() => expect(text()).toContain("Det gick inte alls."));
    answers[LOAD] = loaded;
    fireEvent.click(button("Försök igen"));
    await waitFor(() => expect(text()).toContain("Saldo per vecka"));
    answers[LOAD] = REFUSED;
    answers["POST /reports/cash-forecast/rows/p1/cancel"] = { data: {} };
    fireEvent.click(button("Stryk prognosraden"));
    fireEvent.click(await screen.findByRole("button", { name: "Stryk" }));
    await waitFor(() => expect(button("Försök igen")).toBeTruthy());
    expect(text()).toContain("Saldo per vecka");
  });

  it("adds a row a week ahead by default, and a cost is never revenue", async () => {
    answers["POST /reports/cash-forecast/rows"] = { data: {} };
    await show();
    fireEvent.click(button("Lägg till prognosrad"));
    const amount = await screen.findByLabelText("Belopp (kr)");
    expect((screen.getByLabelText("Datum") as HTMLInputElement).value).toBe(
      "2026-03-09",
    );
    fireEvent.change(amount, { target: { value: "-1" } });
    expect(text()).toContain("Ange ett belopp över noll.");
    expect(button("Lägg till").disabled).toBe(true);
    fireEvent.change(amount, { target: { value: "1 250,50" } });
    fireEvent.click(screen.getByText("Ut", { selector: "button, button *" }));
    fireEvent.change(screen.getByLabelText("Anteckning"), {
      target: { value: "  " },
    });
    fireEvent.click(button("Lägg till"));
    await waitFor(() => expect(count(LOAD)).toBe(2));
    expect(
      calls.find((c) => c.key === "POST /reports/cash-forecast/rows")?.body,
    ).toEqual({
      expected_date: "2026-03-09",
      amount: 1250.5,
      direction: "out",
      category: "other",
      confidence: "likely",
      note: null,
    });
    expect(toast).toHaveBeenCalledWith({ title: "Prognosraden är tillagd" });
  });

  it("offers a viewer no writes", async () => {
    viewer.canWrite = false;
    await show();
    expect(text()).toContain("Hyra · boom");
    expect(
      screen.queryByRole("button", { name: "Stryk prognosraden" }),
    ).toBeNull();
    expect(
      screen.queryByRole("button", { name: "Lägg till prognosrad" }),
    ).toBeNull();
  });
});
