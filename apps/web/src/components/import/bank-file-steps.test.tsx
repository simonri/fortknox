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
import type {
  BankFileParseResult,
  ParsedBankTransaction,
} from "@/lib/import/bank-file/types";
import sv from "@/messages/sv.json";
import type { IngestResult } from "@/types";
import BankFileConfirmStep from "./BankFileConfirmStep";
import BankFileImportHistory from "./BankFileImportHistory";
import BankFilePreviewStep from "./BankFilePreviewStep";
import BankFileResultStep from "./BankFileResultStep";
import BankFileUploadStep from "./BankFileUploadStep";
import { CloseImportedYearsOffer } from "./CloseImportedYearsOffer";
import { FiscalYearGapNotice } from "./FiscalYearGapNotice";

// Accounted has no component tests for these steps; the cases pin what each decides itself.

const state = vi.hoisted(() => ({
  apiFetch: vi.fn(),
  toast: vi.fn(),
  invalidate: vi.fn(),
  refresh: vi.fn(),
  role: "owner",
  canWrite: true,
  accounts: [] as { account_number: string; account_name: string }[],
  periods: [] as object[],
}));

vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch: state.apiFetch }));
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast: state.toast }),
}));
vi.mock("@/contexts/CompanyContext", () => ({
  useCompany: () => ({ role: state.role }),
}));
vi.mock("@/components/ui/viewer-lock", () => ({
  useViewerLock: () => ({ canWrite: state.canWrite, lockedTitle: undefined }),
}));
vi.mock("@/lib/reference-data/hooks", () => ({
  useAccounts: () => ({ accounts: state.accounts }),
  useFiscalPeriods: () => ({ periods: state.periods, refresh: state.refresh }),
}));
vi.mock("@/lib/reference-data/invalidate", () => ({
  invalidateReferenceData: state.invalidate,
}));
vi.mock("@/components/auth/HrefLink", () => ({
  Link: ({ href, children }: { href: string; children: ReactNode }) => (
    <a href={href}>{children}</a>
  ),
}));
vi.mock("@tanstack/react-router", () => ({
  Link: ({ to, children }: { to: string; children: ReactNode }) => (
    <a href={to}>{children}</a>
  ),
}));
vi.mock("@/lib/dates/iso", async (original) => ({
  ...(await original<typeof import("@/lib/dates/iso")>()),
  todayIsoStockholm: () => "2026-09-24",
}));

beforeEach(() => {
  state.role = "owner";
  state.canWrite = true;
  state.accounts = [
    { account_number: "1930", account_name: "Företagskonto" },
    { account_number: "1940", account_name: "Sparkonto" },
    { account_number: "2440", account_name: "Leverantörsskulder" },
  ];
  state.periods = [];
});

afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

function show(node: ReactNode) {
  return render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      {node}
    </IntlProvider>,
  );
}

const text = (node: Element | null) =>
  (node?.textContent ?? "").replace(/\s/g, " ");
const button = (name: string | RegExp) =>
  screen.getByRole<HTMLButtonElement>("button", { name });
const answer = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });

function tx(over: Partial<ParsedBankTransaction>): ParsedBankTransaction {
  return {
    date: "2026-03-02",
    description: "Hyra",
    amount: -100,
    currency: "SEK",
    ...over,
  };
}

function parsed(
  transactions: ParsedBankTransaction[],
  over: Partial<BankFileParseResult> = {},
): BankFileParseResult {
  return {
    format: "seb",
    format_name: "SEB",
    transactions,
    date_from: "2026-03-01",
    date_to: "2026-03-31",
    issues: [],
    stats: {
      total_rows: transactions.length,
      parsed_rows: transactions.length,
      skipped_rows: 0,
      total_income: 0,
      total_expenses: 0,
    },
    ...over,
  };
}

const CARD = { name: "Företagskort", ledger_account: "2893" };

describe("BankFileUploadStep", () => {
  const picker = (container: HTMLElement) =>
    container.querySelector<HTMLInputElement>('input[type="file"]');

  it("takes statement files and files without an extension, and no others", () => {
    const onFileSelect = vi.fn();
    const { container } = show(
      <BankFileUploadStep
        onFileSelect={onFileSelect}
        isLoading={false}
        error={null}
      />,
    );
    const pick = (name: string) => {
      const file = new File(["x"], name);
      const input = picker(container);
      expect(input).not.toBeNull();
      if (input) fireEvent.change(input, { target: { files: [file] } });
      return file;
    };
    pick("kvitto.pdf");
    expect(onFileSelect).not.toHaveBeenCalled();
    for (const name of ["Utdrag.CSV", "utdrag.xlsx", "BGMAX"]) {
      const file = pick(name);
      expect(onFileSelect).toHaveBeenLastCalledWith(file, undefined);
    }
    expect(onFileSelect).toHaveBeenCalledTimes(3);
  });

  it("points a skattekontoutdrag to its own import and names what failed", () => {
    show(
      <BankFileUploadStep
        onFileSelect={() => {}}
        isLoading={false}
        error="Okänt format"
        skattekontoDetected
      />,
    );
    expect(
      screen
        .getByRole("link", { name: "Öppna skattekonto-importen" })
        .getAttribute("href"),
    ).toBe("/import?mode=skattekonto");
    expect(screen.getByText("Kunde inte läsa filen")).toBeTruthy();
    expect(screen.getByText("Okänt format")).toBeTruthy();
  });
});

describe("BankFilePreviewStep", () => {
  it("sums per currency and marks the rows that already exist", () => {
    const { container } = show(
      <BankFilePreviewStep
        parseResult={parsed([
          tx({ amount: 2500, currency: "USD", description: "Payout" }),
          tx({ amount: 1000, description: "Kund" }),
          tx({ amount: -250, description: "Hyra" }),
        ])}
        duplicateInfo={{ duplicate_row_indexes: [1], duplicate_count: 1 }}
        onContinue={() => {}}
        onBack={() => {}}
      />,
    );
    expect(text(container)).toContain("Inkomster1 000 kr2 500 US$Utgifter");
    const rows = within(screen.getByRole("table")).getAllByRole("row");
    expect(rows.map((r) => text(r).includes("Finns redan"))).toEqual([
      false,
      false,
      true,
      false,
    ]);
    expect(button("Fortsätt").disabled).toBe(false);
  });

  it("stops at a row the file has wrong", () => {
    show(
      <BankFilePreviewStep
        parseResult={parsed([tx({})], {
          issues: [{ row: 4, message: "Ogiltigt datum", severity: "error" }],
        })}
        onContinue={() => {}}
        onBack={() => {}}
      />,
    );
    expect(screen.getByText("Rad 4: Ogiltigt datum")).toBeTruthy();
    expect(button("Fortsätt").disabled).toBe(true);
  });

  it("reads a card statement as purchases and payments, with the sign switch", () => {
    const onFlip = vi.fn();
    const { container } = show(
      <BankFilePreviewStep
        parseResult={parsed([
          tx({ amount: -349, description: "ICA" }),
          tx({ amount: -51, description: "SJ" }),
          tx({ amount: 400, description: "Inbetalning, tack" }),
        ])}
        card={CARD}
        cardSignsFlipped
        onCardSignsFlippedChange={onFlip}
        onContinue={() => {}}
        onBack={() => {}}
      />,
    );
    expect(text(container)).toContain("2 köp");
    expect(text(container)).toContain("1 inbetalning");
    expect(text(container)).not.toContain("avgift");
    fireEvent.click(screen.getByRole("switch"));
    expect(onFlip).toHaveBeenCalledWith(false);
  });
});

describe("BankFileConfirmStep", () => {
  const base = { onBack: () => {}, isLoading: false };

  it("imports to 1930 and counts the rows that are not already there", () => {
    const onExecute = vi.fn();
    show(
      <BankFileConfirmStep
        {...base}
        parseResult={parsed([tx({}), tx({}), tx({})])}
        duplicateInfo={{ duplicate_row_indexes: [0], duplicate_count: 1 }}
        onExecute={onExecute}
      />,
    );
    fireEvent.click(button("Importera 2 transaktioner"));
    expect(onExecute).toHaveBeenCalledWith({
      skip_duplicates: true,
      auto_categorize: false,
      settlement_account: "1930",
    });
  });

  it("starts on the first 19xx account when there is no 1930", () => {
    state.accounts = [
      { account_number: "2440", account_name: "Leverantörsskulder" },
      { account_number: "1950", account_name: "Bank B" },
      { account_number: "1940", account_name: "Bank A" },
    ];
    const onExecute = vi.fn();
    show(
      <BankFileConfirmStep
        {...base}
        parseResult={parsed([tx({})])}
        onExecute={onExecute}
      />,
    );
    fireEvent.click(button("Importera 1 transaktioner"));
    expect(onExecute.mock.calls[0]?.[0].settlement_account).toBe("1940");
  });

  it("keeps a file whose bank account is known to that account", () => {
    const onExecute = vi.fn();
    const { container } = show(
      <BankFileConfirmStep
        {...base}
        parseResult={parsed([tx({})], {
          account: {
            iban: null,
            clearing: "8327",
            account_number: "123456789",
          },
        })}
        accountMatch={{ ledger_account: "1940", ledger_accounts: ["1940"] }}
        onExecute={onExecute}
      />,
    );
    expect(screen.queryByRole("combobox")).toBeNull();
    expect(text(container)).toContain("som redan finns på 1940");
    expect(text(container)).toContain("Sparkonto");
    fireEvent.click(button("Importera 1 transaktioner"));
    expect(onExecute.mock.calls[0]?.[0].settlement_account).toBe("1940");
  });

  it("imports a card statement to its card, and says why the last try failed", () => {
    const onExecute = vi.fn();
    show(
      <BankFileConfirmStep
        {...base}
        parseResult={parsed([tx({}), tx({}), tx({})])}
        duplicateInfo={{ duplicate_row_indexes: [2], duplicate_count: 1 }}
        card={CARD}
        error="Perioden är låst"
        onExecute={onExecute}
      />,
    );
    expect(screen.queryByRole("combobox")).toBeNull();
    expect(screen.getByText("Perioden är låst")).toBeTruthy();
    fireEvent.click(button("Importera 2 rader till Företagskort (2893)"));
    expect(onExecute.mock.calls[0]?.[0].settlement_account).toBe("2893");
  });
});

describe("BankFileResultStep", () => {
  const result = (over: Partial<IngestResult>) =>
    ({
      imported: 0,
      duplicates: 0,
      auto_categorized: 0,
      auto_matched_invoices: 0,
      errors: 0,
      ...over,
    }) as IngestResult;

  it("says what was imported and what is left to book", () => {
    show(
      <BankFileResultStep
        result={result({ imported: 5, duplicates: 2, auto_categorized: 1 })}
        onNewImport={() => {}}
        transactionsHref="/transactions?account=card"
        card={{ name: "Företagskort" }}
      />,
    );
    expect(
      screen.getByText("2 rader hoppades över eftersom de redan finns."),
    ).toBeTruthy();
    expect(
      screen.getByText("4 transaktioner behöver bokföras manuellt."),
    ).toBeTruthy();
    expect(
      screen
        .getByRole("link", { name: "Bokför kortköpen" })
        .getAttribute("href"),
    ).toBe("/transactions?account=card");
  });

  it("shows the database's error when nothing landed", () => {
    show(
      <BankFileResultStep
        result={result({
          errors: 3,
          first_error: { message: "refused", details: "why", code: "23514" },
        } as Partial<IngestResult>)}
        onNewImport={() => {}}
      />,
    );
    expect(screen.getByText("refused: why (23514)")).toBeTruthy();
    expect(screen.queryByRole("link")).toBeNull();
  });
});

describe("BankFileImportHistory", () => {
  const row = (over: object) => ({
    id: "imp-1",
    filename: "mars.csv",
    file_format: "lansforsakringar",
    imported_count: 7,
    status: "completed",
    created_at: "2026-03-31T10:00:00Z",
    ...over,
  });

  it("lists the imports by format name, with undo on completed ones only", async () => {
    state.apiFetch.mockResolvedValue(
      answer({
        data: [
          row({}),
          row({ id: "imp-2", file_format: "oldbank", status: "undone" }),
          row({ id: "imp-3", status: "strange" }),
        ],
      }),
    );
    show(<BankFileImportHistory />);
    const table = await screen.findByRole("table");
    expect(state.apiFetch).toHaveBeenCalledWith("/import/bank-file?limit=20");
    const rows = within(table).getAllByRole("row").slice(1);
    expect(text(rows[0] ?? null)).toContain("Länsförsäkringar");
    expect(text(rows[1] ?? null)).toContain("oldbank");
    expect(text(rows[1] ?? null)).toContain("Ångrad");
    expect(text(rows[2] ?? null)).toContain("strange");
    expect(within(table).getAllByRole("button")).toHaveLength(1);
  });

  it("undoes an import after a confirm and reports what it left alone", async () => {
    state.apiFetch
      .mockResolvedValueOnce(answer({ data: [row({})] }))
      .mockResolvedValueOnce(
        answer({
          deletedTransactions: 5,
          skippedBooked: 2,
          skippedMatchHistory: 0,
        }),
      )
      .mockResolvedValueOnce(answer({ data: [row({ status: "undone" })] }));
    show(<BankFileImportHistory />);
    fireEvent.click(await screen.findByRole("button", { name: "Ångra" }));
    fireEvent.click(
      await screen.findByRole("button", { name: "Ångra import" }),
    );
    await waitFor(() =>
      expect(state.toast).toHaveBeenCalledWith({
        title: "Import ångrad",
        description:
          "5 transaktioner borttagna. 2 bokförda transaktioner hoppades över.",
      }),
    );
    expect(state.apiFetch.mock.calls[1]).toEqual([
      "/import/bank-file/imp-1/undo",
      { method: "DELETE" },
    ]);
    await waitFor(() => expect(screen.getByText("Ångrad")).toBeTruthy());
  });

  it("keeps undo from a viewer and offers a retry when the read fails", async () => {
    state.canWrite = false;
    state.apiFetch
      .mockResolvedValueOnce(answer({}, 500))
      .mockResolvedValueOnce(answer({ data: [row({})] }));
    show(<BankFileImportHistory />);
    await screen.findByText("Kunde inte hämta importhistoriken.");
    fireEvent.click(screen.getByRole("button"));
    await screen.findByRole("table");
    expect(button("Ångra").disabled).toBe(true);
  });
});

const year = (id: string, y: number, over: object = {}) => ({
  id,
  name: `FY ${y}`,
  period_start: `${y}-01-01`,
  period_end: `${y}-12-31`,
  is_closed: false,
  closed_externally: false,
  locked_at: null,
  ...over,
});

describe("CloseImportedYearsOffer", () => {
  it("renders nothing for a member or when no earlier year is open", () => {
    state.periods = [year("b", 2026), year("a", 2025)];
    state.role = "member";
    expect(show(<CloseImportedYearsOffer />).container.innerHTML).toBe("");
    cleanup();
    state.role = "owner";
    state.periods = [year("b", 2026), year("a", 2025, { is_closed: true })];
    expect(show(<CloseImportedYearsOffer />).container.innerHTML).toBe("");
  });

  it("closes the years oldest first and stops at the first refusal", async () => {
    state.periods = [year("c", 2026), year("b", 2025), year("a", 2024)];
    state.apiFetch
      .mockResolvedValueOnce(answer({ data: {} }))
      .mockResolvedValueOnce(
        answer(
          { error: { code: "X", message: "Obokförda transaktioner finns" } },
          409,
        ),
      );
    const onClosed = vi.fn();
    show(<CloseImportedYearsOffer showUnderlagLink onClosed={onClosed} />);
    expect(
      screen.getByText("2 tidigare år är öppna: FY 2024, FY 2025"),
    ).toBeTruthy();
    expect(
      screen
        .getByRole("link", { name: "Importera underlag" })
        .getAttribute("href"),
    ).toBe("/import?mode=underlag");

    fireEvent.click(button("Klarmarkera åren"));
    const dialog = await screen.findByRole("dialog");
    expect(state.apiFetch).not.toHaveBeenCalled();
    fireEvent.click(
      within(dialog).getByRole("button", { name: "Klarmarkera åren" }),
    );
    await waitFor(() => expect(state.toast).toHaveBeenCalled());
    expect(state.apiFetch.mock.calls).toEqual([
      ["/bookkeeping/fiscal-periods/a/close-external", { method: "POST" }],
      ["/bookkeeping/fiscal-periods/b/close-external", { method: "POST" }],
    ]);
    expect(state.toast).toHaveBeenCalledWith({
      title: "FY 2025 kunde inte klarmarkeras",
      description: "Obokförda transaktioner finns",
      variant: "destructive",
    });
    expect(onClosed).toHaveBeenCalledTimes(1);
    expect(state.invalidate).toHaveBeenCalledWith("ref:fiscal-periods");
  });
});

describe("FiscalYearGapNotice", () => {
  it("names the missing years, and is silent when the chain is whole", () => {
    state.periods = [year("a", 2023), year("c", 2025)];
    show(<FiscalYearGapNotice />);
    expect(screen.getByText(/Ett räkenskapsår saknas/)).toBeTruthy();
    expect(
      screen.getByText(
        "2024-01-01 till 2024-12-31 (mellan FY 2023 och FY 2025)",
      ),
    ).toBeTruthy();
    cleanup();
    state.periods = [year("a", 2024), year("c", 2025)];
    expect(show(<FiscalYearGapNotice />).container.innerHTML).toBe("");
  });
});
