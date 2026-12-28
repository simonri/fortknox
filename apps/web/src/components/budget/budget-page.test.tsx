// @vitest-environment jsdom
import { TooltipProvider } from "@fortknox/ui/components/tooltip-provider";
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
import {
  CopyActualsDialog,
  NewBudgetDialog,
  SpreadDialog,
} from "./BudgetDialogs";
import { BudgetGrid } from "./BudgetGrid";
import { BudgetImportDialog } from "./BudgetImportDialog";
import { BudgetPage } from "./BudgetPage";

/**
 * reports.web.06 part 1 (Accounted tests only the grid model, lib/budgets/grid.test.ts): the /budget page over the
 * network answered here, with its report hook, API calls and grid model as they are.
 */

const scope = vi.hoisted(() => ({
  periodId: "fy1" as string | null,
  ready: true,
  dimensions: [] as { sie_dim_no: string; name: string }[],
}));
const viewer = vi.hoisted(() => ({ canWrite: true }));
const toast = vi.hoisted(() => vi.fn());
const ACCOUNTS = vi.hoisted(() => [
  { account_number: "1930", account_name: "Bank", account_class: 1 },
  { account_number: "3001", account_name: "Försäljning", account_class: 3 },
  { account_number: "5010", account_name: "Lokalhyra", account_class: 5 },
]);

vi.mock("@/lib/browser/api-auth", () => ({
  withApiAuth: async (_url: string, init: RequestInit) => init,
}));
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast }),
}));
vi.mock("@/components/providers/FiscalScopeProvider", () => ({
  useFiscalScope: () => scope,
}));
vi.mock("@/components/ui/viewer-lock", () => ({
  useViewerLock: () => ({
    canWrite: viewer.canWrite,
    lockedTitle: viewer.canWrite ? undefined : "Läsbehörighet",
  }),
}));
vi.mock("@/components/ui/empty-state", () => ({
  EmptyNoFiscalYear: () => <p>inget räkenskapsår</p>,
  EmptyState: ({ title }: { title: string }) => <p>{title}</p>,
  LoadError: ({ title, onRetry }: { title: string; onRetry: () => void }) => (
    <button type="button" onClick={onRetry}>
      {title}
    </button>
  ),
}));
vi.mock("@/lib/reference-data/hooks", () => ({
  useAccounts: () => ({ accounts: ACCOUNTS }),
  useDimensions: () => ({ dimensions: scope.dimensions }),
}));
vi.mock("@/components/dimensions/DimensionCombobox", () => ({
  default: ({ onChange }: { onChange: (code: string) => void }) => (
    <button type="button" onClick={() => onChange("P1")}>
      välj P1
    </button>
  ),
}));
vi.mock("@/components/bookkeeping/AccountCombobox", () => ({
  default: ({
    accounts,
    onChange,
    onCommit,
  }: {
    accounts: { account_number: string }[];
    onChange: (account: string) => void;
    onCommit?: (account: string) => void;
  }) =>
    accounts.map(({ account_number }) => (
      <button
        key={account_number}
        type="button"
        onClick={() => (onCommit ?? onChange)(account_number)}
      >
        välj {account_number}
      </button>
    )),
}));

const BUDGET = {
  budget_id: "b1",
  fiscal_period_id: "fy1",
  name: "Plan A",
  is_default: true,
  archived: false,
};
const GRID = {
  budget: BUDGET,
  fiscal_period: {
    fiscal_period_id: "fy1",
    name: "2026",
    period_start: "2026-01-01",
    period_end: "2026-02-28",
  },
  months: ["2026-01", "2026-02"],
  mode: "untagged",
  dimensions: null,
  editable: true,
  has_tagged_lines: false,
  // The SIE sign: revenue negative.
  rows: [
    {
      account_number: "3001",
      account_name: "Försäljning",
      amounts: [-1000, -2000.5],
    },
    { account_number: "5010", account_name: "Lokalhyra", amounts: [300, 0] },
  ],
};
const COUNTS = { inserted: 1, updated: 0, deleted: 0, unchanged: 0 };
const REFUSED = { error: { code: "X", message: "Budgeten är låst." } };

/** Answers by "METHOD path"; a refusal (an `error` body) comes back as 400. */
let answers: Record<string, unknown>;
let calls: { key: string; search: string; body: unknown }[];

beforeEach(() => {
  scope.periodId = "fy1";
  scope.dimensions = [];
  Element.prototype.scrollIntoView = () => {};
  viewer.canWrite = true;
  calls = [];
  answers = {
    "GET /budgets": { data: { budgets: [BUDGET] } },
    "GET /budgets/b1/grid": { data: GRID },
  };
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: string | Request, init?: RequestInit) => {
      const request = new Request(input, init);
      const url = new URL(request.url);
      const key = `${request.method} ${url.pathname}`;
      const type = request.headers.get("Content-Type") ?? "";
      calls.push({
        key,
        search: url.search,
        body: type.includes("json") ? await request.json() : null,
      });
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

const wrap = (element: React.ReactElement) => (
  <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
    <TooltipProvider>{element}</TooltipProvider>
  </IntlProvider>
);
const show = (element: React.ReactElement) => render(wrap(element));
const plain = (text: string | null | undefined) =>
  (text ?? "").replace(/\s/g, " ").replace(/−/g, "-");
const text = () => plain(document.body.textContent);
const button = (name: string) =>
  screen.getByRole("button", { name }) as HTMLButtonElement;
const cell = (label: string) =>
  screen.getByLabelText(label) as HTMLInputElement;
const type = (input: HTMLElement, value: string) => {
  fireEvent.focus(input);
  fireEvent.change(input, { target: { value } });
  fireEvent.blur(input);
};
const sent = (key: string) =>
  calls.filter((c) => c.key === key).map((c) => c.body);
const lastRow = () =>
  [...(document.querySelector("tbody tr:last-child")?.children ?? [])].map(
    (c) => plain(c.textContent),
  );

describe("BudgetPage", () => {
  it("shows the default budget in the resultatrapport's sign with the budgeted result", async () => {
    show(<BudgetPage />);
    await waitFor(() => expect(cell("3001 2026-01")).toBeTruthy());
    expect(plain(cell("3001 2026-01").value)).toBe("1 000");
    expect(plain(cell("5010 2026-01").value)).toBe("-300");
    expect(cell("5010 2026-02").value).toBe("");
    expect(lastRow()[0]).toBe("Budgeterat resultat");
    expect(lastRow()[1]).toBe("700");
    expect(calls[0].search).toBe("?fiscal_period_id=fy1");
  });

  it("saves only the changed cells, in the SIE sign, and reads the grid again", async () => {
    answers["POST /budgets/b1/lines"] = { data: COUNTS };
    show(<BudgetPage />);
    await waitFor(() => expect(cell("5010 2026-02")).toBeTruthy());
    expect(button("Spara").disabled).toBe(true);
    type(cell("5010 2026-02"), "-450,50");
    type(cell("3001 2026-01"), "1000");
    fireEvent.click(button("Spara"));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith({ title: "1 cell sparad" }),
    );
    expect(sent("POST /budgets/b1/lines")).toEqual([
      {
        lines: [
          {
            account_number: "5010",
            month: "2026-02",
            amount: 450.5,
            dimensions: {},
          },
        ],
      },
    ]);
    await waitFor(() => expect(sent("GET /budgets/b1/grid").length).toBe(2));
  });

  it("keeps the edits and gives the reason when the save is refused", async () => {
    answers["POST /budgets/b1/lines"] = REFUSED;
    show(<BudgetPage />);
    await waitFor(() => expect(cell("5010 2026-02")).toBeTruthy());
    type(cell("5010 2026-02"), "-450");
    fireEvent.click(button("Spara"));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        expect.objectContaining({
          title: "Budgeten sparades inte",
          variant: "destructive",
        }),
      ),
    );
    expect(plain(cell("5010 2026-02").value)).toBe("-450");
    fireEvent.click(button("Ångra ändringar"));
    expect(cell("5010 2026-02").value).toBe("");
  });

  it("adds a resultatkonto as an empty row, and offers no balance account", async () => {
    answers["GET /budgets/b1/grid"] = { data: { ...GRID, rows: [] } };
    show(<BudgetPage />);
    await waitFor(() => expect(text()).toContain("Inga belopp ännu."));
    expect(screen.queryByText("välj 1930")).toBeNull();
    fireEvent.click(screen.getByText("välj 5010"));
    expect(cell("5010 2026-01").value).toBe("");
    expect(text()).toContain("5 Övriga externa kostnader");
  });

  it("shows a summed budget read-only and says why", async () => {
    answers["GET /budgets/b1/grid"] = {
      data: { ...GRID, mode: "sum", editable: false, has_tagged_lines: true },
    };
    show(<BudgetPage />);
    await waitFor(() =>
      expect(text()).toContain("Summerat går inte att redigera"),
    );
    expect(screen.queryByLabelText("3001 2026-01")).toBeNull();
    expect(screen.getByLabelText("Visa").textContent).toBe("Summerat");
  });

  it("opens the year's default before the first budget in the list", async () => {
    answers["GET /budgets"] = {
      data: {
        budgets: [{ ...BUDGET, budget_id: "b0", is_default: false }, BUDGET],
      },
    };
    show(<BudgetPage />);
    await waitFor(() => expect(text()).toContain("Lokalhyra"));
    expect(sent("GET /budgets/b1/grid").length).toBe(1);
  });

  it("reads one dimension value's lines once a value is picked, and saves on its tag", async () => {
    scope.dimensions = [{ sie_dim_no: "6", name: "Projekt" }];
    answers["POST /budgets/b1/lines"] = { data: COUNTS };
    show(<BudgetPage />);
    await waitFor(() => expect(text()).toContain("Lokalhyra"));
    fireEvent.keyDown(screen.getByLabelText("Visa"), { key: "Enter" });
    fireEvent.click(await screen.findByRole("option", { name: "Per Projekt" }));
    expect(text()).toContain("Välj ett värde för att se dess budget.");
    answers["GET /budgets/b1/grid"] = {
      data: { ...GRID, mode: "tag", dimensions: { "6": "P1" } },
    };
    fireEvent.click(button("välj P1"));
    await waitFor(() => expect(cell("5010 2026-02")).toBeTruthy());
    expect(
      calls.filter((c) => c.key.endsWith("/grid")).map((c) => c.search),
    ).toEqual(["", "?dim_no=6&dim_code=P1"]);
    type(cell("5010 2026-02"), "-10");
    fireEvent.click(button("Spara"));
    await waitFor(() => expect(toast).toHaveBeenCalled());
    expect(sent("POST /budgets/b1/lines")).toEqual([
      {
        lines: [
          {
            account_number: "5010",
            month: "2026-02",
            amount: 10,
            dimensions: { "6": "P1" },
          },
        ],
      },
    ]);
  });

  it("locks a viewer out of writing", async () => {
    viewer.canWrite = false;
    show(<BudgetPage />);
    await waitFor(() => expect(text()).toContain("Lokalhyra"));
    expect(screen.queryByLabelText("3001 2026-01")).toBeNull();
    expect(button("Ny budget").disabled).toBe(true);
    expect(button("Importera").title).toBe("Läsbehörighet");
  });

  it("tells no year, no budget and a failed read apart", async () => {
    scope.periodId = null;
    show(<BudgetPage />);
    expect(text()).toContain("inget räkenskapsår");
    expect(calls).toEqual([]);
    cleanup();
    scope.periodId = "fy1";
    answers["GET /budgets"] = { data: { budgets: [] } };
    show(<BudgetPage />);
    await waitFor(() => expect(text()).toContain("Ingen budget för året"));
    cleanup();
    answers["GET /budgets"] = REFUSED;
    show(<BudgetPage />);
    await waitFor(() => expect(button("Budgeten är låst.")).toBeTruthy());
    answers["GET /budgets"] = { data: { budgets: [BUDGET] } };
    fireEvent.click(button("Budgeten är låst."));
    await waitFor(() => expect(text()).toContain("Lokalhyra"));
  });

  it("deletes the budget once confirmed", async () => {
    answers["DELETE /budgets/b1"] = { data: { deleted: true } };
    show(<BudgetPage />);
    await waitFor(() => expect(text()).toContain("Lokalhyra"));
    fireEvent.keyDown(button("Fler åtgärder"), { key: "Enter" });
    fireEvent.click(
      await screen.findByRole("menuitem", { name: "Ta bort budget" }),
    );
    await waitFor(() => expect(text()).toContain("Ta bort Plan A?"));
    expect(sent("DELETE /budgets/b1")).toEqual([]);
    answers["GET /budgets"] = { data: { budgets: [] } };
    fireEvent.click(button("Ta bort"));
    await waitFor(() => expect(text()).toContain("Ingen budget för året"));
    expect(sent("DELETE /budgets/b1").length).toBe(1);
  });

  it("makes another budget the year's default", async () => {
    answers["GET /budgets"] = {
      data: { budgets: [{ ...BUDGET, is_default: false }] },
    };
    answers["PATCH /budgets/b1"] = { data: { budget: BUDGET } };
    show(<BudgetPage />);
    await waitFor(() => expect(text()).toContain("Lokalhyra"));
    fireEvent.keyDown(button("Fler åtgärder"), { key: "Enter" });
    fireEvent.click(
      await screen.findByRole("menuitem", { name: "Gör till standard" }),
    );
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith({
        title: "Budgeten är nu årets standard",
      }),
    );
    expect(sent("PATCH /budgets/b1")).toEqual([{ is_default: true }]);
  });
});

describe("BudgetGrid", () => {
  const onCellChange = vi.fn();
  const grid = () =>
    show(
      <BudgetGrid
        months={["2026-01"]}
        rows={[
          { account_number: "5010", account_name: "Hyra", amounts: [-300.25] },
        ]}
        editable
        onCellChange={onCellChange}
      />,
    );

  it("shows whole kronor at rest and the exact amount while typing", () => {
    grid();
    const input = cell("5010 2026-01");
    expect(plain(input.value)).toBe("-300");
    fireEvent.focus(input);
    expect(plain(input.value)).toBe("-300,25");
  });

  it("commits an amount and an emptied cell as 0, and nothing else", () => {
    grid();
    const input = cell("5010 2026-01");
    type(input, "-400,5");
    type(input, "");
    expect(onCellChange.mock.calls).toEqual([
      ["5010", 0, -400.5],
      ["5010", 0, 0],
    ]);
    onCellChange.mockClear();
    type(input, "hyra");
    type(input, "-300,25");
    expect(onCellChange).not.toHaveBeenCalled();
    expect(plain(input.value)).toBe("-300");
  });

  it("drops the draft on Escape", () => {
    grid();
    const input = cell("5010 2026-01");
    input.focus();
    fireEvent.change(input, { target: { value: "-999" } });
    fireEvent.keyDown(input, { key: "Escape" });
    expect(onCellChange).not.toHaveBeenCalled();
    expect(plain(input.value)).toBe("-300");
  });
});

describe("the budget dialogs", () => {
  const onDone = vi.fn();
  const onOpenChange = vi.fn();
  const dialog = { open: true, onOpenChange, budgetId: "b1", onDone };

  it("creates a budget by its trimmed name, or says why not", async () => {
    const onCreated = vi.fn();
    answers["POST /budgets"] = REFUSED;
    show(
      <NewBudgetDialog
        open
        onOpenChange={onOpenChange}
        fiscalPeriodId="fy1"
        onCreated={onCreated}
      />,
    );
    const name = screen.getByLabelText("Namn");
    fireEvent.change(name, { target: { value: "  " } });
    expect(button("Skapa").disabled).toBe(true);
    fireEvent.change(name, { target: { value: " Plan B " } });
    fireEvent.click(button("Skapa"));
    await waitFor(() => expect(text()).toContain("Budgeten är låst."));
    expect(onOpenChange).not.toHaveBeenCalled();
    answers["POST /budgets"] = { data: { budget: BUDGET } };
    fireEvent.click(button("Skapa"));
    await waitFor(() => expect(onCreated).toHaveBeenCalledWith(BUDGET));
    expect(sent("POST /budgets")[1]).toEqual({
      fiscal_period_id: "fy1",
      name: "Plan B",
    });
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  it("spreads a yearly amount in the SIE sign on the grid's tag, and says when it fell back to even", async () => {
    answers["POST /budgets/b1/spread"] = {
      data: { ...COUNTS, fell_back_to_even: true },
    };
    show(
      <SpreadDialog
        {...dialog}
        dimensions={{ "6": "P1" }}
        accounts={ACCOUNTS as never}
      />,
    );
    fireEvent.change(screen.getByLabelText("Belopp för året"), {
      target: { value: "-1 200,50" },
    });
    expect(button("Fördela").disabled).toBe(true);
    fireEvent.click(screen.getByText("välj 5010"));
    fireEvent.click(button("Fördela"));
    await waitFor(() => expect(onDone).toHaveBeenCalled());
    expect(sent("POST /budgets/b1/spread")).toEqual([
      {
        account_number: "5010",
        amount: 1200.5,
        method: "even",
        dimensions: { "6": "P1" },
      },
    ]);
    expect(toast).toHaveBeenCalledWith({
      title: "Årsbeloppet är fördelat",
      description:
        "Förra året hade inget utfall på kontot, så beloppet fördelades lika.",
    });
  });

  it("previews the copy before writing it, within -100 to 1000 percent", async () => {
    const NO_TAG = {};
    answers["POST /budgets/b1/copy-actuals"] = {
      data: { ...COUNTS, accounts: ["3001", "5010"] },
    };
    show(<CopyActualsDialog {...dialog} dimensions={NO_TAG} />);
    await waitFor(() => expect(text()).toContain("Utfallet för 2 konton"));
    expect(calls.map((c) => c.search)).toEqual(["?dry_run=true"]);
    const percent = screen.getByLabelText("Ändring i procent");
    fireEvent.change(percent, { target: { value: "-101" } });
    expect(button("Kopiera").disabled).toBe(true);
    fireEvent.change(percent, { target: { value: "2,5" } });
    fireEvent.click(button("Kopiera"));
    await waitFor(() => expect(onDone).toHaveBeenCalled());
    expect(calls[1]).toEqual({
      key: "POST /budgets/b1/copy-actuals",
      search: "",
      body: { percent_change: 2.5 },
    });
  });

  it("offers no copy when last year booked nothing", async () => {
    answers["POST /budgets/b1/copy-actuals"] = {
      data: { ...COUNTS, accounts: [] },
    };
    show(<CopyActualsDialog {...dialog} dimensions={{}} />);
    await waitFor(() =>
      expect(text()).toContain("Förra året har inget bokfört utfall"),
    );
    expect(button("Kopiera").disabled).toBe(true);
  });

  it("previews an import, reads it again when a choice changes, then writes it", async () => {
    const RESULT = {
      ...COUNTS,
      deleted: 3,
      format: "long",
      sign: "revenue_positive",
      detected_sign: "revenue_positive",
      replace: true,
      rows_read: 9,
      cells: 2,
      accounts: 1,
      mapped_accounts: [],
      skipped: {
        accounts_not_in_chart: ["5999"],
        balance_accounts: ["1930"],
        unknown_objects: [{ dim_no: "6", code: "P9" }],
        rows: 3,
        months_outside_year: 1,
        unreadable: [{ line: 4, reason: "amount" }],
        unreadable_count: 1,
      },
      file_years: [],
      class_totals: [{ account_class: 3, amount: 5000 }],
      result: 5000,
      sign_suspect: true,
    };
    answers["POST /budgets/b1/import/preview"] = { data: RESULT };
    answers["POST /budgets/b1/import"] = { data: RESULT };
    const append = vi.spyOn(FormData.prototype, "append");
    const parts = () =>
      append.mock.calls.slice(-2).map(([name, value]) => `${name}=${value}`);
    show(<BudgetImportDialog {...dialog} budgetName="Plan A" />);
    expect(button("Importera").disabled).toBe(true);
    const file = new File(["konto;belopp"], "budget.csv");
    fireEvent.change(
      document.querySelector("input[type=file]") as HTMLInputElement,
      { target: { files: [file] } },
    );
    await waitFor(() =>
      expect(text()).toContain(
        "2 belopp på 1 konto läses in från kalkylarket (en rad per belopp). 3 befintliga belopp tas bort.",
      ),
    );
    expect(text()).toContain("kontrollera tecknet innan du importerar");
    expect(text()).toContain("3 Rörelsens inkomster/intäkter5 000");
    for (const line of [
      "kontoplanen: 5999",
      "resultatkonton): 1930",
      "dimensionerna: 6 P9",
      "1 rad för ett annat räkenskapsår",
      "1 rad kunde inte läsas (rad 4).",
    ])
      expect(text()).toContain(line);
    expect(append.mock.calls.map(([name]) => name)).toEqual([
      "file",
      "replace",
    ]);
    fireEvent.click(screen.getByText("Debet positivt (SIE)"));
    fireEvent.click(screen.getByRole("switch"));
    await waitFor(() =>
      expect(sent("POST /budgets/b1/import/preview").length).toBe(3),
    );
    expect(parts()).toEqual(["sign=debit_positive", "replace=true"]);
    expect(sent("POST /budgets/b1/import")).toEqual([]);
    await waitFor(() => expect(button("Importera").disabled).toBe(false));
    fireEvent.click(button("Importera"));
    await waitFor(() => expect(onDone).toHaveBeenCalled());
    expect(sent("POST /budgets/b1/import").length).toBe(1);
    expect(toast).toHaveBeenCalledWith({ title: "2 belopp inlästa" });
  });

  it("says why a file cannot be read, and offers no import", async () => {
    answers["POST /budgets/b1/import/preview"] = REFUSED;
    show(<BudgetImportDialog {...dialog} budgetName="Plan A" />);
    fireEvent.change(
      document.querySelector("input[type=file]") as HTMLInputElement,
      { target: { files: [new File(["x"], "budget.txt")] } },
    );
    await waitFor(() => expect(text()).toContain("Budgeten är låst."));
    expect(button("Importera").disabled).toBe(true);
  });
});
