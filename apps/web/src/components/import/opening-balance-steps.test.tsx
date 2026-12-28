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
import { makeNotice } from "@/lib/import/notices";
import type {
  DetectedColumns,
  ParsedOpeningBalanceRow,
} from "@/lib/import/opening-balance/types";
import sv from "@/messages/sv.json";
import OpeningBalanceColumnMappingStep from "./OpeningBalanceColumnMappingStep";
import OpeningBalanceEditStep from "./OpeningBalanceEditStep";
import OpeningBalancePeriodStep from "./OpeningBalancePeriodStep";
import OpeningBalanceResultStep from "./OpeningBalanceResultStep";
import OpeningBalanceRowEditor, {
  type EditableRow,
  type OpeningBalanceEditorState,
} from "./OpeningBalanceRowEditor";
import OpeningBalanceUploadStep from "./OpeningBalanceUploadStep";
import { PossibleDuplicateChoice } from "./PossibleDuplicateChoice";
import RegisterColumnMappingStep from "./RegisterColumnMappingStep";

// Accounted tests only the result step's way back to SIE; the cases pin what each step decides itself.

const state = vi.hoisted(() => ({
  periods: [] as object[],
  loading: false,
}));

vi.mock("@/lib/reference-data/hooks", () => ({
  useFiscalPeriods: () => ({
    periods: state.periods,
    isLoading: state.loading,
  }),
}));
vi.mock("@/components/auth/HrefLink", () => ({
  Link: ({ href, children }: { href: string; children: ReactNode }) => (
    <a href={href}>{children}</a>
  ),
}));

beforeEach(() => {
  state.periods = [];
  state.loading = false;
});

afterEach(cleanup);

const inSwedish = (node: ReactNode) => (
  <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
    {node}
  </IntlProvider>
);
const show = (node: ReactNode) => render(inSwedish(node));
const text = (node: Element | null) =>
  (node?.textContent ?? "").replace(/\s/g, " ");
const button = (name: string | RegExp) =>
  screen.getByRole<HTMLButtonElement>("button", { name });

function row(over: Partial<EditableRow>): EditableRow {
  return {
    id: `id-${over.account_number}`,
    account_number: "1930",
    account_name: "Företagskonto",
    debit_amount: 0,
    credit_amount: 0,
    validation_errors: [],
    bas_match: null,
    ...over,
  };
}

const HEADERS = ["Konto", "", "Debet", "Kredit"];
const PREVIEW = [["1930", "Bank", "100", ""]];

describe("OpeningBalanceColumnMappingStep", () => {
  const detected = (over: Partial<DetectedColumns>): DetectedColumns => ({
    account_number_col: 0,
    account_name_col: null,
    layout: "debit_credit",
    balance_col: null,
    debit_col: 2,
    credit_col: 3,
    confidence: 0.4,
    ...over,
  });

  function mapping(columns: DetectedColumns) {
    const onConfirm = vi.fn();
    show(
      <OpeningBalanceColumnMappingStep
        headers={HEADERS}
        previewRows={PREVIEW}
        detectedColumns={columns}
        onConfirm={onConfirm}
        onBack={() => {}}
      />,
    );
    return onConfirm;
  }

  it("confirms the columns of its layout only, as chosen by the user", () => {
    const onConfirm = mapping(detected({ balance_col: 1 }));
    expect(screen.getByRole("columnheader", { name: "Kolumn 2" })).toBeTruthy();
    fireEvent.click(button("Fortsätt"));
    expect(onConfirm).toHaveBeenCalledWith({
      account_number_col: 0,
      account_name_col: null,
      layout: "debit_credit",
      balance_col: null,
      debit_col: 2,
      credit_col: 3,
      confidence: 1,
    });
  });

  it.each([
    ["no account number", { account_number_col: -1 }],
    ["only a debit column", { credit_col: null }],
    ["a net layout without a balance", { layout: "net" as const }],
  ])("waits with %s", (_, over) => {
    mapping(detected(over));
    expect(button("Fortsätt").disabled).toBe(true);
  });
});

describe("OpeningBalanceRowEditor", () => {
  function edit(rows: EditableRow[]) {
    const onChange = vi.fn();
    show(<OpeningBalanceRowEditor initialRows={rows} onChange={onChange} />);
    return () => onChange.mock.lastCall?.[0] as OpeningBalanceEditorState;
  }
  const amounts = (label: "Debet" | "Kredit") =>
    screen.getAllByRole<HTMLInputElement>("textbox", { name: label });

  it("merges rows of one account, with their errors", () => {
    const now = edit([
      row({ account_number: "1930", debit_amount: 0.1, account_name: "" }),
      row({
        account_number: "19 30",
        debit_amount: 0.2,
        account_name: "Bank",
        validation_errors: ["Fel"],
      }),
      row({ account_number: "2010", credit_amount: 0.3 }),
    ]);
    expect(
      now().rows.map((r) => [
        r.account_number,
        r.account_name,
        r.debit_amount,
        r.validation_errors,
      ]),
    ).toEqual([
      ["1930", "Bank", 0.3, ["Fel"]],
      ["2010", "Företagskonto", 0, []],
    ]);
    expect(now().totals.isBalanced).toBe(true);
    expect(now().canSubmit).toBe(false);
  });

  it("keeps the typed text and carries the amount beside it", () => {
    const now = edit([
      row({ account_number: "1930", debit_amount: 100 }),
      row({ account_number: "2010", credit_amount: 125.5 }),
    ]);
    expect(now().canSubmit).toBe(false);
    const debit = amounts("Debet")[0];
    fireEvent.change(debit, { target: { value: "125," } });
    expect(debit.value).toBe("125,");
    expect(now().rows[0].debit_amount).toBe(125);
    fireEvent.change(debit, { target: { value: "125,5" } });
    fireEvent.blur(debit);
    expect(debit.value).toBe("125,50");
    expect(now().canSubmit).toBe(true);
  });

  it("refuses a result account, a half-typed one and an empty new row", () => {
    const now = edit([
      row({ account_number: "1930", debit_amount: 100 }),
      row({ account_number: "2010", credit_amount: 100 }),
    ]);
    const account = screen.getAllByPlaceholderText("1930")[1];
    fireEvent.change(account, { target: { value: "3001" } });
    expect(now().rows[1].validation_errors).toEqual([
      "Resultatkonto (klass 3)",
    ]);
    fireEvent.change(account, { target: { value: "20x1" } });
    expect(now().rows[1].validation_errors).toEqual(["Ogiltigt kontonummer"]);
    expect(now().canSubmit).toBe(false);
    fireEvent.change(account, { target: { value: "2010" } });
    expect(now().canSubmit).toBe(true);
    fireEvent.click(button("Lägg till rad"));
    expect(now().rows).toHaveLength(3);
    expect(now().canSubmit).toBe(false);
    fireEvent.click(screen.getAllByRole("button", { name: "Ta bort" })[2]);
    expect(now().canSubmit).toBe(true);
  });

  it.each([
    ["over", 100.4, 100, 0, 0.4],
    ["under", 100, 100.4, 0.4, 0],
  ])(
    "rounds a debit %s by less than a krona to 2099",
    (_, debit, credit, addedDebit, addedCredit) => {
      const now = edit([
        row({ account_number: "1930", debit_amount: debit }),
        row({ account_number: "2010", credit_amount: credit }),
      ]);
      fireEvent.click(button(/^Avrunda/));
      expect(now().rows[2]).toMatchObject({
        account_number: "2099",
        debit_amount: addedDebit,
        credit_amount: addedCredit,
      });
      expect(now().canSubmit).toBe(true);
    },
  );

  it("says how far off a larger difference is, and rounds nothing away", () => {
    edit([
      row({ account_number: "1930", debit_amount: 150 }),
      row({ account_number: "2010", credit_amount: 100 }),
    ]);
    expect(screen.queryByRole("button", { name: /^Avrunda/ })).toBeNull();
    expect(text(document.body)).toContain(
      "Debet och kredit balanserar inte. Differens: 50,00 SEK.",
    );
  });

  it("fills the difference on a double-click, on the side that is short", () => {
    const now = edit([
      row({ account_number: "1930", debit_amount: 150 }),
      row({ account_number: "2010", debit_amount: 20 }),
    ]);
    fireEvent.doubleClick(amounts("Debet")[1]);
    expect(now().rows[1].debit_amount).toBe(20);
    fireEvent.doubleClick(amounts("Kredit")[1]);
    expect(now().rows[1]).toMatchObject({
      debit_amount: 0,
      credit_amount: 150,
    });
    expect(now().canSubmit).toBe(true);
  });

  it("suggests BAS accounts by number and takes the one picked", async () => {
    const now = edit([
      row({ account_number: "", account_name: "", debit_amount: 100 }),
    ]);
    fireEvent.change(screen.getByPlaceholderText("1930"), {
      target: { value: "1930" },
    });
    const choice = await waitFor(() =>
      screen.getByRole("button", { name: /^1930/ }),
    );
    fireEvent.mouseDown(choice);
    expect(now().rows[0].account_number).toBe("1930");
    expect(now().rows[0].account_name).not.toBe("");
    expect(now().rows[0].bas_match).toBe(now().rows[0].account_name);
    expect(screen.queryByRole("button", { name: /^1930/ })).toBeNull();
  });
});

describe("OpeningBalanceEditStep", () => {
  const parsed = (over: Partial<ParsedOpeningBalanceRow>) => ({
    row_index: 1,
    account_number: "1930",
    account_name: "Bank",
    debit_amount: 0,
    credit_amount: 0,
    is_valid: true,
    validation_errors: [],
    bas_match: null,
    ...over,
  });

  it("hands on the balanced rows, and leaves the balance notice to the grid", () => {
    const onContinue = vi.fn();
    show(
      <OpeningBalanceEditStep
        rows={[
          parsed({ debit_amount: 100 }),
          parsed({ account_number: "2010", credit_amount: 100 }),
        ]}
        onContinue={onContinue}
        onBack={() => {}}
        notices={[
          makeNotice("ob_unbalanced", "action", {
            debit: "1",
            credit: "2",
            diff: "1",
          }),
          makeNotice("ob_no_periods", "action"),
        ]}
      />,
    );
    expect(text(document.body)).not.toContain("balanserar inte");
    expect(text(document.body)).toContain("Inga räkenskapsperioder hittades");
    fireEvent.click(button("Fortsätt"));
    expect(
      onContinue.mock.calls[0]?.[0].map((r: EditableRow) => r.account_number),
    ).toEqual(["1930", "2010"]);
  });

  it("stops at rows that do not balance", () => {
    show(
      <OpeningBalanceEditStep
        rows={[
          parsed({ debit_amount: 100 }),
          parsed({ account_number: "2010", credit_amount: 90 }),
        ]}
        onContinue={() => {}}
        onBack={() => {}}
      />,
    );
    expect(button("Fortsätt").disabled).toBe(true);
  });
});

describe("OpeningBalancePeriodStep", () => {
  const period = (id: string, over: object = {}) => ({
    id,
    name: `År ${id}`,
    period_start: `${id}-01-01`,
    period_end: `${id}-12-31`,
    is_closed: false,
    locked_at: null,
    opening_balances_set: false,
    ...over,
  });
  const balanced = [
    row({ account_number: "1930", debit_amount: 100 }),
    row({ account_number: "2010", credit_amount: 100 }),
  ];
  const step = (onExecute = vi.fn(), over: object = {}) => (
    <OpeningBalancePeriodStep
      rows={balanced}
      onExecute={onExecute}
      onBack={() => {}}
      isLoading={false}
      error={null}
      {...over}
    />
  );

  it("books on the open year without an opening balance", () => {
    state.periods = [
      period("2024", { is_closed: true }),
      period("2025", { opening_balances_set: true }),
      period("2026"),
    ];
    const onExecute = vi.fn();
    show(step(onExecute));
    fireEvent.click(button("Bokför ingående balanser"));
    expect(onExecute).toHaveBeenCalledWith("2026", false);
  });

  it("replaces the opening balance of the only open year, and says so", () => {
    state.periods = [period("2025", { opening_balances_set: true })];
    const onExecute = vi.fn();
    show(step(onExecute));
    expect(text(document.body)).toContain(
      "Perioden har redan ingående balanser.",
    );
    fireEvent.click(button("Ersätt ingående balanser"));
    expect(onExecute).toHaveBeenCalledWith("2025", true);
  });

  it("keeps the chosen year when the list refreshes", () => {
    state.periods = [period("2025", { opening_balances_set: true })];
    const onExecute = vi.fn();
    const view = show(step(onExecute));
    state.periods = [...state.periods, period("2026")];
    view.rerender(inSwedish(step(onExecute)));
    fireEvent.click(button("Ersätt ingående balanser"));
    expect(onExecute).toHaveBeenCalledWith("2025", true);
  });

  it("stops when the chosen year is locked meanwhile", () => {
    state.periods = [period("2026")];
    const view = show(step());
    expect(button("Bokför ingående balanser").disabled).toBe(false);
    state.periods = [period("2026", { locked_at: "2026-06-01T00:00:00Z" })];
    view.rerender(inSwedish(step()));
    expect(button("Bokför ingående balanser").disabled).toBe(true);
  });

  it.each([
    ["locked", { locked_at: "2026-01-01T00:00:00Z" }],
    ["closed", { is_closed: true }],
  ])("cannot book when every year is %s", (_, over) => {
    state.periods = [period("2025", over)];
    show(step());
    expect(button("Bokför ingående balanser").disabled).toBe(true);
  });

  it("refuses rows that do not balance and shows why the last try failed", () => {
    state.periods = [period("2026")];
    show(
      step(vi.fn(), { rows: [balanced[0]], error: "Räkenskapsåret är låst" }),
    );
    expect(text(document.body)).toContain(
      "Balanserar inte (differens 100,00 SEK)",
    );
    expect(screen.getByText("Räkenskapsåret är låst")).toBeTruthy();
    expect(button("Bokför ingående balanser").disabled).toBe(true);
  });

  it("points to the fiscal years when there is none", () => {
    show(step());
    expect(text(document.body)).toContain("Inga räkenskapsperioder hittades");
  });
});

describe("OpeningBalanceResultStep", () => {
  const result = {
    success: true,
    journal_entry_id: "je-1",
    fiscal_period_id: "fp-1",
    lines_created: 19,
    total_debit: 1029555.88,
    total_credit: 1029555.88,
  };

  it("links to the booked voucher and names a correction as one", () => {
    const view = show(
      <OpeningBalanceResultStep result={result} onNewImport={() => {}} />,
    );
    expect(screen.getByText("Ingående balanser bokförda")).toBeTruthy();
    expect(text(view.container)).toContain("1 029 556");
    expect(
      screen
        .getByRole("link", { name: "Visa verifikation" })
        .getAttribute("href"),
    ).toBe("/bookkeeping/je-1");
    view.rerender(
      inSwedish(
        <OpeningBalanceResultStep
          result={{ ...result, reversed_entry_id: "je-0" }}
          onNewImport={() => {}}
        />,
      ),
    );
    expect(screen.getByText("Ingående balanser korrigerade")).toBeTruthy();
  });

  it("says what failed and offers another try", () => {
    const onNewImport = vi.fn();
    show(
      <OpeningBalanceResultStep
        result={{ ...result, success: false, error: "Perioden är stängd" }}
        onNewImport={onNewImport}
      />,
    );
    expect(screen.getByText("Perioden är stängd")).toBeTruthy();
    expect(screen.queryByRole("link")).toBeNull();
    fireEvent.click(button("Försök igen"));
    expect(onNewImport).toHaveBeenCalledOnce();
  });
});

describe("OpeningBalanceUploadStep", () => {
  it("takes spreadsheets and no others, and offers the way out of an error", () => {
    const onFileSelect = vi.fn();
    const onClick = vi.fn();
    const { container } = show(
      <OpeningBalanceUploadStep
        onFileSelect={onFileSelect}
        isLoading={false}
        error="Det här är en bankfil"
        errorAction={{ label: "Till bankimporten", onClick }}
      />,
    );
    const input = container.querySelector('input[type="file"]') as Element;
    for (const name of ["ib.pdf", "ib.XLSX", "ib.csv"])
      fireEvent.change(input, { target: { files: [new File(["x"], name)] } });
    expect(onFileSelect.mock.calls.map(([f]) => f.name)).toEqual([
      "ib.XLSX",
      "ib.csv",
    ]);
    fireEvent.click(button("Till bankimporten"));
    expect(onClick).toHaveBeenCalledOnce();
  });
});

describe("RegisterColumnMappingStep", () => {
  const specs = [
    { key: "name" as const, label: "Namn", required: true },
    { key: "email" as const, label: "E-post", required: false },
  ];

  it("waits for the required fields, and hands the mapping on", () => {
    const onConfirm = vi.fn();
    const step = (name: number | null) => (
      <RegisterColumnMappingStep
        key={String(name)}
        headers={HEADERS}
        previewRows={PREVIEW}
        specs={specs}
        initial={{ name, email: null }}
        onConfirm={onConfirm}
        onBack={() => {}}
      />
    );
    const view = show(step(null));
    expect(screen.getByText("Namn *")).toBeTruthy();
    expect(within(screen.getByRole("table")).getAllByRole("row")).toHaveLength(
      2,
    );
    expect(button("Fortsätt").disabled).toBe(true);
    view.rerender(inSwedish(step(0)));
    fireEvent.click(button("Fortsätt"));
    expect(onConfirm).toHaveBeenCalledWith({ name: 0, email: null });
  });
});

describe("PossibleDuplicateChoice", () => {
  it.each([
    ["customer", false, "Ny", "kunden Acme"],
    ["customer", true, "Samma kund", "kunden Acme"],
    ["supplier", true, "Samma leverantör", "leverantören Acme"],
  ] as const)(
    "shows a %s (confirmed: %s) as %s",
    (party, confirmed, shown, named) => {
      show(
        <PossibleDuplicateChoice
          party={party}
          existingName="Acme"
          confirmed={confirmed}
          onChange={() => {}}
        />,
      );
      const choice = screen.getByRole("combobox");
      expect(choice.textContent).toBe(shown);
      expect(choice.getAttribute("aria-label")).toContain(named);
    },
  );
});
