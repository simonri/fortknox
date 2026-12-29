// @vitest-environment jsdom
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
import type { TheaterModel } from "@/lib/import/theater-model";
import type { ImportPreview, ImportResult } from "@/lib/import/types";
import sv from "@/messages/sv.json";
import ImportResultStep from "./ImportResultStep";
import ImportReviewStep, {
  type ImportExecuteOptions,
} from "./ImportReviewStep";

// The wizard's English text is sie-import-english.test.ts (import_export.web.04). Accounted has no other component test
// for these steps; the cases pin what each decides itself.

const state = vi.hoisted(() => ({
  apiFetch: vi.fn(),
  confirm: vi.fn(),
  canWrite: true,
  isSandbox: false,
  settings: null as object | null,
  company: { id: "c1" },
  sequences: ["A"] as string[],
  ibVouchers: [] as { import_batch_id: string | null }[],
  extensions: new Set(["enable-banking"]),
}));

vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch: state.apiFetch }));
vi.mock("@/contexts/CompanyContext", () => ({
  useCompany: () => ({ company: state.company, isSandbox: state.isSandbox }),
}));
vi.mock("@/lib/hooks/use-can-write", () => ({
  useCanWrite: () => ({ canWrite: state.canWrite }),
}));
vi.mock("@/lib/hooks/use-unsaved-changes", () => ({
  useUnsavedChanges: () => {},
}));
vi.mock("@/lib/reference-data/hooks", () => ({
  useCompanySettings: () => ({ settings: state.settings }),
  useFiscalPeriods: () => ({ periods: [] }),
}));
vi.mock("@/lib/extensions/enabled-extensions", () => ({
  ENABLED_EXTENSION_IDS: state.extensions,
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
vi.mock("@fortknox/ui/components/destructive-confirm-dialog", () => ({
  DestructiveConfirmDialog: () => null,
  useDestructiveConfirm: () => ({ dialogProps: {}, confirm: state.confirm }),
}));
vi.mock("./TheaterCanvas", () => ({
  default: ({ settled }: { settled?: boolean }) => (
    <div data-testid="canvas" data-settled={String(!!settled)} />
  ),
}));

const answer = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });

beforeEach(() => {
  state.canWrite = true;
  state.isSandbox = false;
  state.settings = null;
  state.sequences = ["A"];
  state.ibVouchers = [];
  state.apiFetch.mockImplementation(async (path: string) =>
    path.startsWith("/bookkeeping/voucher-sequences")
      ? answer({
          data: state.sequences.map((voucher_series) => ({ voucher_series })),
        })
      : answer({ data: state.ibVouchers }),
  );
  vi.stubGlobal("matchMedia", () => ({
    matches: true,
    addEventListener: () => {},
    removeEventListener: () => {},
  }));
});

afterEach(() => {
  cleanup();
  vi.resetAllMocks();
  vi.unstubAllGlobals();
});

const wrap = (node: ReactNode) => (
  <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
    {node}
  </IntlProvider>
);

const preview: ImportPreview = {
  companyName: "Testbolaget AB",
  orgNumber: "5560000001",
  fiscalYearStart: "2025-01-01",
  fiscalYearEnd: "2025-12-31",
  accountCount: 120,
  voucherCount: 340,
  transactionLineCount: 1200,
  openingBalanceTotal: 50000,
  trialBalance: { totalDebit: 50000, totalCredit: 50000, isBalanced: true },
  mappingStatus: { total: 120, mapped: 118, unmapped: 2, lowConfidence: 3 },
  excludedSystemAccounts: [],
  voucherSeriesInFile: ["A"],
  issues: [],
};

const model: TheaterModel = {
  companyName: "Testbolaget AB",
  years: [{ start: "2025-01-01", end: "2025-12-31" }],
  buckets: [],
  accounts: [],
  counterparties: [],
  totalVouchers: 340,
  totalCounterparties: 7,
};

const copy = sv.import;
const text = () => (document.body.textContent ?? "").replace(/\s/g, " ");
const start = () =>
  screen.getByRole<HTMLButtonElement>("button", {
    name: copy.sie_review.start_import,
  });
const ibSwitch = () =>
  screen.getByRole("switch", { name: copy.sie_review.import_opening_balances });

function review(
  over: Partial<Parameters<typeof ImportReviewStep>[0]> = {},
  onExecute = vi.fn(async (_: ImportExecuteOptions) => {}),
) {
  const props = {
    preview,
    mappings: [],
    onExecute,
    onBack: () => {},
    isLoading: false,
    ...over,
  };
  const view = render(wrap(<ImportReviewStep {...props} />));
  return {
    onExecute,
    again: (next: Partial<typeof props>) =>
      view.rerender(wrap(<ImportReviewStep {...props} {...next} />)),
    options: () => {
      fireEvent.click(start());
      return onExecute.mock.lastCall?.[0];
    },
  };
}

/** Both reads answered and the series defaults settled. */
async function settled() {
  await waitFor(() =>
    expect(
      screen
        .getAllByRole<HTMLButtonElement>("combobox")
        .every((box) => !box.disabled),
    ).toBe(true),
  );
}

describe("ImportReviewStep", () => {
  it("reads the file's year and submits the defaults", async () => {
    const { options } = review();
    await settled();
    expect(state.apiFetch).toHaveBeenCalledWith(
      "/import/sie/opening-balance-vouchers?from_date=2025-01-01&to_date=2025-12-31",
    );
    expect(options()).toEqual({
      createFiscalPeriod: true,
      importOpeningBalances: true,
      importTransactions: true,
      updateAccountNames: true,
      voucherSeries: "A",
      openingBalanceSeries: "M",
      markImportedNoDocRequired: false,
    });
  });

  it("takes the company's default series and keeps the opening balance out of it and the file's", async () => {
    state.settings = { default_voucher_series: "O" };
    state.sequences = ["A", "B"];
    const { options } = review({
      preview: { ...preview, voucherSeriesInFile: ["m"] },
    });
    await settled();
    expect(options()).toMatchObject({
      voucherSeries: "O",
      openingBalanceSeries: "P",
    });
  });

  it("turns opening balances off when the year has them, except the ones the replaced import booked", async () => {
    state.ibVouchers = [{ import_batch_id: "import-0" }];
    const { again, options } = review();
    await waitFor(() =>
      expect(ibSwitch().getAttribute("aria-checked")).toBe("false"),
    );
    expect(text()).toContain(copy.ib_exists_hint);

    fireEvent.click(ibSwitch());
    expect(options()?.importOpeningBalances).toBe(true);
    fireEvent.click(ibSwitch());
    again({ replacingImportId: "import-0" });
    expect(ibSwitch().getAttribute("aria-checked")).toBe("true");
    expect(text()).not.toContain(copy.ib_exists_hint);
  });

  it("keeps the opening balances on when the read fails", async () => {
    const logged = vi.spyOn(console, "error").mockImplementation(() => {});
    state.apiFetch.mockImplementation(async () => answer({}, 500));
    review();
    await waitFor(() => expect(logged).toHaveBeenCalled());
    expect(ibSwitch().getAttribute("aria-checked")).toBe("true");
  });

  it("holds another organisation's file until it is confirmed, and says so to the server", async () => {
    const { options } = review({
      preview: {
        ...preview,
        orgNumberMismatch: true,
        companyOrgNumber: "5560000002",
      },
    });
    await settled();
    expect(start().disabled).toBe(true);
    fireEvent.click(screen.getByRole("checkbox"));
    expect(start().disabled).toBe(false);
    expect(options()?.confirmOrgNumberMismatch).toBe(true);
  });

  it("starts nothing for a reader or a blocked append, and shows why a start was refused", async () => {
    const { again } = review({ blocked: true, error: "Året är låst" });
    await settled();
    expect(start().disabled).toBe(true);
    expect(screen.getByRole("alert").textContent).toContain("Året är låst");
    state.canWrite = false;
    again({ blocked: false, error: null });
    expect(start().disabled).toBe(true);
    expect(start().title).toBe(copy.sie_review.read_only);
  });

  it("plays the theater while it imports, or counts the seconds without a model", async () => {
    vi.useFakeTimers();
    try {
      const { again } = review({ isLoading: true });
      await act(async () => {
        vi.advanceTimersByTime(3000);
      });
      expect(text()).toContain("3s");
      expect(screen.queryByTestId("canvas")).toBeNull();

      again({ isLoading: true, theaterModel: model });
      await act(async () => {
        vi.advanceTimersByTime(1000);
      });
      expect(screen.getByTestId("canvas").dataset.settled).toBe("false");
      // Reduced motion: every line at once, and the held last line.
      expect(text()).toContain(copy.theater_balance_ok);
      expect(text()).toContain(`${copy.theater_writing} 4s`);
    } finally {
      vi.useRealTimers();
    }
  });
});

const done: ImportResult = {
  success: true,
  importId: "import-1",
  fiscalPeriodId: "period-1",
  openingBalanceEntryId: "ib-1",
  journalEntriesCreated: 340,
  journalEntryIds: [],
  accountsCreated: 4,
  errors: [],
  warnings: [],
};
const hrefs = () =>
  [...document.querySelectorAll("a")].map((a) => a.getAttribute("href"));

function result(
  over: Partial<Parameters<typeof ImportResultStep>[0]> = {},
): void {
  render(
    wrap(<ImportResultStep result={done} onNewImport={() => {}} {...over} />),
  );
}

describe("ImportResultStep", () => {
  it("lists what was imported and offers the bank next", () => {
    result();
    expect(text()).toContain(copy.sie_result.success_title);
    expect(text()).toContain(copy.sie_result.opening_balances_imported);
    expect(hrefs()).toEqual([
      "/import?mode=psd2",
      "/import?mode=bank",
      "/bookkeeping",
      "/reports",
    ]);
  });

  it("offers no live bank connection in the sandbox", () => {
    state.isSandbox = true;
    result();
    expect(hrefs()).not.toContain("/import?mode=psd2");
    expect(hrefs()).toContain("/import?mode=bank");
  });

  it("tells the story when the theater ran and entries were booked", () => {
    result({ preview, theaterModel: model });
    expect(screen.getByTestId("canvas").dataset.settled).toBe("true");
    expect(text()).toContain(copy.reveal_eyebrow);
    expect(text()).toContain(copy.reveal_tie_ok);
    expect(text()).not.toContain(copy.sie_result.vouchers_created);
    cleanup();

    result({
      preview,
      theaterModel: model,
      result: { ...done, journalEntriesCreated: 0 },
    });
    expect(screen.queryByTestId("canvas")).toBeNull();
    expect(text()).toContain(copy.sie_result.vouchers_created);
  });

  it("does not claim a balance over a skipped unbalanced voucher", () => {
    result({
      preview,
      theaterModel: model,
      result: {
        ...done,
        details: {
          retriedBatches: 0,
          failedBatches: 0,
          skippedVouchers: {
            unbalanced: 1,
            unmapped: 0,
            singleLine: 0,
            empty: 0,
            total: 1,
          },
        },
      },
    });
    expect(text()).not.toContain(copy.reveal_tie_ok);
    expect(text()).toContain(copy.result_skipped_label);
  });

  it("shows the opening balances that differ from the file", () => {
    result({
      result: {
        ...done,
        details: {
          retriedBatches: 0,
          failedBatches: 0,
          openingBalanceDifferences: [
            { account: "1930", file: 100, books: 80, difference: 20 },
          ],
        },
      },
    });
    expect(text()).toContain(copy.ib_differs_result_title);
    expect(text()).toContain(copy.ib_continuity_col_books);
    expect(
      screen
        .getAllByRole("cell")
        .map((cell) => cell.textContent?.replace(/\s/g, " ")),
    ).toEqual(["1930", "100", "80", "20"]);
  });

  it("lists the errors of a failed import and offers no way on", () => {
    result({
      result: {
        ...done,
        success: false,
        errors: ["Rad 12 är trasig", "Rad 12 är trasig"],
      },
      onUndo: () => {},
    });
    expect(text()).toContain(copy.sie_result.failed_title);
    expect(screen.getAllByText("Rad 12 är trasig")).toHaveLength(2);
    expect(hrefs()).toEqual([]);
    expect(
      screen.queryByRole("button", { name: copy.sie_result.undo_import }),
    ).toBeNull();
  });

  it("undoes the import only after the confirm", async () => {
    const onUndo = vi.fn();
    state.confirm.mockResolvedValueOnce(false).mockResolvedValueOnce(true);
    result({ onUndo });
    const undo = screen.getByRole("button", {
      name: copy.sie_result.undo_import,
    });
    await act(async () => fireEvent.click(undo));
    expect(onUndo).not.toHaveBeenCalled();
    await act(async () => fireEvent.click(undo));
    expect(onUndo).toHaveBeenCalledWith("import-1");
  });
});
