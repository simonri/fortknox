// @vitest-environment jsdom
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import type { ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import sv from "@/messages/sv.json";
import type { DimensionCrossLine, DimensionCrossReport } from "@/types";
import DimensionCrossView from "./lazy-views/DimensionCrossView";

/** Resultat per två dimensioner (no Accounted test renders it), with the report hooks as they are and the network answered here. */

const state = vi.hoisted(() => ({
  dimensions: [] as unknown[],
  loading: false,
}));
vi.mock("@/lib/browser/api-auth", () => ({
  withApiAuth: async (_url: string, init: RequestInit) => init,
}));
vi.mock("@/lib/reference-data/hooks", () => ({
  useDimensions: () => ({
    dimensions: state.dimensions,
    isLoading: state.loading,
  }),
}));
vi.mock("@/components/auth/HrefLink", () => ({
  Link: ({ href, children }: { href: string; children: ReactNode }) => (
    <a href={href}>{children}</a>
  ),
}));
vi.mock("@/components/reports/ReportExportMenu", () => ({
  ReportExportMenu: ({
    items,
  }: {
    items: { format: string; href: string }[];
  }) =>
    items.map((item) => (
      <a key={item.format} href={item.href}>
        {item.format}
      </a>
    )),
}));
/** Radix opens its list with pointer capture, which jsdom has not: the same choices as a native select. */
vi.mock("@fortknox/ui/components/select", async () => {
  const { Children, isValidElement } = await import("react");
  type Props = Record<string, any>;
  const SelectTrigger = (_props: Props) => null;
  const Pass = ({ children }: Props) => children;
  return {
    SelectTrigger,
    SelectContent: Pass,
    SelectValue: () => null,
    SelectItem: ({ value, children }: Props) => (
      <option value={value}>{children}</option>
    ),
    Select: ({ value, onValueChange, children }: Props) => {
      const parts = Children.toArray(children).filter((child) =>
        isValidElement<Props>(child),
      );
      const trigger = parts.find((part) => part.type === SelectTrigger);
      return (
        <select
          aria-label={trigger?.props["aria-label"]}
          value={value}
          onChange={(event) => onValueChange(event.target.value)}
        >
          {parts.filter((part) => part !== trigger)}
        </select>
      );
    },
  };
});

const report = (
  over: Partial<DimensionCrossReport> = {},
): DimensionCrossReport => ({
  dim_a: { sie_dim_no: "6", name: "Projekt" },
  dim_b: { sie_dim_no: "1", name: "Kostnadsställe" },
  accounts: { from: "3000", to: "8999" },
  rows: [
    { code: "P1", name: "Altan" },
    { code: null, name: null },
  ],
  columns: [
    { code: "KS1", name: "Butik" },
    { code: null, name: null },
  ],
  cells: [
    [1000, 0.004],
    [0, -1500.5],
  ],
  row_totals: [1000, -1500.5],
  column_totals: [1000, -1500.5],
  total: -500.5,
  period: { start: "2026-03-01", end: "2026-03-31" },
  ...over,
});

const line = (over: Partial<DimensionCrossLine> = {}): DimensionCrossLine => ({
  line_id: "l1",
  journal_entry_id: "je1",
  entry_date: "2026-03-05",
  voucher_series: "A",
  voucher_number: 7,
  description: "Verifikationstext",
  line_description: null,
  account_number: "3001",
  debit_amount: 0,
  credit_amount: 1000,
  dimensions: {},
  ...over,
});

const NEXT = {
  after_date: "2026-03-05",
  after_voucher: 7,
  after_line: "l1",
};

/** The answers of the report and of its lines; undefined is a 500. */
let answers: {
  report: (query: URLSearchParams) => unknown;
  lines: (query: URLSearchParams) => unknown;
};
const fetchMock = vi.fn(async (input: string, _init?: RequestInit) => {
  const url = new URL(input);
  const data = url.pathname.endsWith("/lines")
    ? answers.lines(url.searchParams)
    : answers.report(url.searchParams);
  return data === undefined
    ? new Response(
        JSON.stringify({ error: { code: "X", message: "Det gick inte." } }),
        { status: 500 },
      )
    : new Response(JSON.stringify({ data }), { status: 200 });
});
const fetched = (path: string) =>
  fetchMock.mock.calls
    .map(([url]) => new URL(url))
    .filter((url) => url.pathname === path)
    .map((url) => Object.fromEntries(url.searchParams));
const REPORT = "/reports/dimension-cross";
const LINES = "/reports/dimension-cross/lines";
const WINDOW = {
  period_id: "p",
  from_date: "2026-03-01",
  to_date: "2026-03-31",
};

const plain = (text: string | null) =>
  (text ?? "").replace(/\s/g, " ").replace(/\u2212/g, "-");
const rowsOf = (table: HTMLElement) =>
  within(table)
    .getAllByRole("row")
    .map((row) =>
      Array.from(row.children)
        .map((cell) => plain(cell.textContent))
        .join("|"),
    );
const href = (name: string) =>
  screen.getByText(name).closest("a")?.getAttribute("href") ?? "";
const pick = (label: string, value: string) =>
  fireEvent.change(screen.getByLabelText(label), { target: { value } });
const picked = (label: string) =>
  (screen.getByLabelText(label) as HTMLSelectElement).value;
const show = () =>
  render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <DimensionCrossView
        periodId="p"
        dateRange={{ fromDate: "2026-03-01", toDate: "2026-03-31" }}
      />
    </IntlProvider>,
  );
const openCell = async () => {
  show();
  fireEvent.click(
    await screen.findByRole("button", { name: "Visa rader för P1 och KS1" }),
  );
  return screen.findByRole("dialog");
};

beforeEach(() => {
  state.dimensions = [
    { sie_dim_no: 6, name: "Projekt" },
    { sie_dim_no: 1, name: "Kostnadsställe" },
    { sie_dim_no: 20, name: "Region" },
  ];
  state.loading = false;
  answers = {
    report: () => report(),
    lines: () => ({ lines: [line()], has_more: false, next: null }),
  };
  fetchMock.mockClear();
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("DimensionCrossView", () => {
  it("lays the first two dimensions against each other, with totals both ways", async () => {
    show();
    expect(rowsOf(await screen.findByRole("table"))).toEqual([
      "Projekt / Kostnadsställe|KS1|(Utan dimension)|Totalt",
      "P1Altan|1 000,00||1 000,00",
      "(Utan dimension)||-1 500,50|-1 500,50",
      "Totalt|1 000,00|-1 500,50|-500,50 kr",
    ]);
    expect(plain(document.body.textContent)).toContain(
      "2026-03-01 till 2026-03-31",
    );
    expect(screen.getByText(/-500,50 kr|\u2212500,50 kr/).className).toContain(
      "text-destructive",
    );
    expect(fetched(REPORT)).toEqual([{ ...WINDOW, dim_a: "6", dim_b: "1" }]);
    for (const format of ["pdf", "xlsx"]) {
      const url = new URL(href(format));
      expect(url.pathname).toBe(`${REPORT}/${format}`);
      expect(Object.fromEntries(url.searchParams)).toEqual({
        ...WINDOW,
        dim_a: "6",
        dim_b: "1",
      });
    }
  });

  it("swaps the axes by the button and by picking the other axis's dimension", async () => {
    show();
    await screen.findByRole("table");
    fireEvent.click(
      screen.getByRole("button", { name: "Byt rader och kolumner" }),
    );
    expect([picked("Rader"), picked("Kolumner")]).toEqual(["1", "6"]);
    pick("Rader", "6");
    expect([picked("Rader"), picked("Kolumner")]).toEqual(["6", "1"]);
    pick("Kolumner", "20");
    expect([picked("Rader"), picked("Kolumner")]).toEqual(["6", "20"]);
    await waitFor(() =>
      expect(fetched(REPORT).at(-1)).toMatchObject({ dim_a: "6", dim_b: "20" }),
    );
  });

  it("sums the revenue, the costs or a typed range of result accounts", async () => {
    show();
    await screen.findByRole("table");
    expect(screen.getByText("Intäkter 3000-3999")).toBeTruthy();
    pick("Belopp", "revenue");
    await waitFor(() =>
      expect(fetched(REPORT).at(-1)).toMatchObject({
        account_from: "3000",
        account_to: "3999",
      }),
    );
    pick("Belopp", "costs");
    await waitFor(() =>
      expect(fetched(REPORT).at(-1)).toMatchObject({
        account_from: "4000",
        account_to: "7999",
      }),
    );

    const asked = fetched(REPORT).length;
    pick("Belopp", "range");
    const hint = /^Ange två fyrsiffriga resultatkonton mellan 3000 och 8999/;
    expect(screen.getByText(hint)).toBeTruthy();
    for (const [from, to] of [
      ["501", "5999"],
      ["2999", "5999"],
      ["5010", "9000"],
      ["6000", "5999"],
    ]) {
      pick("Från konto", from);
      pick("Till konto", to);
      expect(screen.getByText(hint)).toBeTruthy();
      expect(screen.queryByText("pdf")).toBeNull();
    }
    expect(fetched(REPORT)).toHaveLength(asked);

    pick("Från konto", "50a10");
    expect(picked("Från konto")).toBe("5010");
    await waitFor(() =>
      expect(fetched(REPORT).at(-1)).toMatchObject({
        account_from: "5010",
        account_to: "5999",
      }),
    );
    expect(screen.queryByText(hint)).toBeNull();
  });

  it("asks for two dimensions, once the registry has answered", () => {
    state.dimensions = [];
    state.loading = true;
    const { unmount } = show();
    expect(screen.queryByText("Två dimensioner behövs")).toBeNull();
    unmount();
    state.dimensions = [{ sie_dim_no: 6, name: "Projekt" }];
    state.loading = false;
    show();
    expect(screen.getByText("Två dimensioner behövs")).toBeTruthy();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("says that nothing is tagged when both axes hold only the untagged", async () => {
    const untagged = [{ code: null, name: null }];
    answers.report = () =>
      report({
        rows: untagged,
        columns: untagged,
        cells: [[5]],
        row_totals: [5],
        column_totals: [5],
        total: 5,
      });
    show();
    expect(await screen.findByText("Inga taggade poster")).toBeTruthy();
    expect(screen.queryByRole("table")).toBeNull();
  });

  it("shows why the report failed and asks again", async () => {
    answers.report = () => undefined;
    show();
    await screen.findByText("Det gick inte.");
    answers.report = () => report();
    fireEvent.click(screen.getByRole("button", { name: "Försök igen" }));
    expect(await screen.findByRole("table")).toBeTruthy();
  });
});

describe("the lines behind a cell", () => {
  it("lists them credit minus debit, each to its verifikat", async () => {
    answers.lines = () => ({
      lines: [
        line(),
        line({
          line_id: "l2",
          journal_entry_id: "je2",
          voucher_number: 8,
          line_description: "Radtext",
          account_number: "5010",
          debit_amount: 250.5,
          credit_amount: 0,
        }),
      ],
      has_more: false,
      next: null,
    });
    const dialog = await openCell();
    expect(rowsOf(await within(dialog).findByRole("table"))).toEqual([
      "Datum|Verifikat|Konto|Text|Belopp",
      "2026-03-05|A7|3001|Verifikationstext|1 000,00",
      "2026-03-05|A8|5010|Radtext|-250,50",
    ]);
    expect(
      within(dialog).getByText("A8").closest("a")?.getAttribute("href"),
    ).toBe("/bookkeeping/je2");
    expect(plain(dialog.textContent)).toContain(
      "Rader bakom beloppet · 1 000,00",
    );
    expect(within(dialog).getByText("P1 / KS1")).toBeTruthy();
    expect(within(dialog).queryByText("Visa fler")).toBeNull();
    expect(fetched(LINES)).toEqual([
      { ...WINDOW, dim_a: "6", dim_b: "1", code_a: "P1", code_b: "KS1" },
    ]);
  });

  it("leaves the code of an untagged row or column out", async () => {
    show();
    fireEvent.click(
      await screen.findByRole("button", {
        name: "Visa rader för (Utan dimension) och (Utan dimension)",
      }),
    );
    await screen.findByRole("dialog");
    await waitFor(() =>
      expect(fetched(LINES)).toEqual([{ ...WINDOW, dim_a: "6", dim_b: "1" }]),
    );
  });

  it("appends the next page from the cursor and keeps the rows when it fails", async () => {
    let fails = true;
    answers.lines = (query) => {
      if (!query.has("after_line"))
        return { lines: [line()], has_more: true, next: NEXT };
      if (fails) return undefined;
      return {
        lines: [line({ line_id: "l2", voucher_number: 9 })],
        has_more: false,
        next: null,
      };
    };
    const dialog = await openCell();
    fireEvent.click(await within(dialog).findByText("Visa fler"));
    await within(dialog).findByText("Det gick inte.");
    expect(within(dialog).getByText("A7")).toBeTruthy();
    expect(fetched(LINES).at(-1)).toMatchObject({
      code_a: "P1",
      after_date: "2026-03-05",
      after_voucher: "7",
      after_line: "l1",
    });
    fails = false;
    fireEvent.click(
      within(dialog).getByRole("button", { name: "Försök igen" }),
    );
    await within(dialog).findByText("A9");
    expect(within(dialog).getByText("A7")).toBeTruthy();
    expect(within(dialog).queryByText("Visa fler")).toBeNull();
  });

  it("says when there are none, when they fail, and closes", async () => {
    answers.lines = () => undefined;
    const dialog = await openCell();
    await within(dialog).findByText("Det gick inte.");
    answers.lines = () => ({ lines: [], has_more: false, next: null });
    fireEvent.click(
      within(dialog).getByRole("button", { name: "Försök igen" }),
    );
    await within(dialog).findByText("Inga rader.");
    fireEvent.keyDown(dialog, { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });
});
