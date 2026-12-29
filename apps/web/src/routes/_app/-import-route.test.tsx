// @vitest-environment jsdom
import { createRouter } from "@tanstack/react-router";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { useSyncExternalStore } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Toaster } from "@/components/ui/toaster";
import sv from "@/messages/sv.json";
import { Route } from "@/routes/_app/import";
import { routeTree } from "@/routeTree.gen";

/**
 * import_export.web.01 (no Accounted test renders the page): the import page against the API: which ways in it offers,
 * what a deep link opens, and each wizard's requests and steps. The steps have their own files; here each is the props
 * the page gives it.
 */

type Props = Record<string, any>;
const steps = vi.hoisted(() => {
  const props: Record<string, Record<string, any>> = {};
  const step = (name: string) => (given: Record<string, any>) => {
    props[name] = given;
    return <div data-testid={name} />;
  };
  return { props, step, module: (name: string) => ({ default: step(name) }) };
});
vi.mock("@/components/import/BankFileUploadStep", () =>
  steps.module("bank-upload"),
);
vi.mock("@/components/import/BankFilePreviewStep", () =>
  steps.module("bank-preview"),
);
vi.mock("@/components/import/BankFileColumnMappingStep", () =>
  steps.module("bank-mapping"),
);
vi.mock("@/components/import/BankFileConfirmStep", () =>
  steps.module("bank-confirm"),
);
vi.mock("@/components/import/BankFileResultStep", () =>
  steps.module("bank-result"),
);
vi.mock("@/components/import/BankDepositSpecStep", () =>
  steps.module("deposit-spec"),
);
vi.mock("@/components/import/KustomSettlementImport", () =>
  steps.module("kustom"),
);
vi.mock("@/components/import/OpeningBalanceUploadStep", () =>
  steps.module("ob-upload"),
);
vi.mock("@/components/import/OpeningBalanceColumnMappingStep", () =>
  steps.module("ob-mapping"),
);
vi.mock("@/components/import/OpeningBalanceEditStep", () =>
  steps.module("ob-edit"),
);
vi.mock("@/components/import/OpeningBalancePeriodStep", () =>
  steps.module("ob-period"),
);
vi.mock("@/components/import/OpeningBalanceResultStep", () =>
  steps.module("ob-result"),
);
vi.mock("@/components/import/RegisterImportFlow", () =>
  steps.module("register-flow"),
);
vi.mock("@/components/import/SkattekontoFileUploadStep", () =>
  steps.module("skv-upload"),
);
vi.mock("@/components/import/SkattekontoFilePreviewStep", () =>
  steps.module("skv-preview"),
);
vi.mock("@/components/import/SkattekontoFileResultStep", () =>
  steps.module("skv-result"),
);
vi.mock("@/components/import/SIEUploadStep", () => steps.module("sie-upload"));
vi.mock("@/components/import/SIEPreviewStep", () =>
  steps.module("sie-preview"),
);
vi.mock("@/components/import/AccountMappingStep", () =>
  steps.module("sie-mapping"),
);
vi.mock("@/components/import/ImportReviewStep", () =>
  steps.module("sie-review"),
);
vi.mock("@/components/import/ImportResultStep", () =>
  steps.module("sie-result"),
);
vi.mock("@/components/import/SIEJobProgress", () => steps.module("sie-job"));
vi.mock("@/components/import/SIEExistingYearChoice", () => ({
  SIEExistingYearChoice: steps.step("existing-year"),
}));
vi.mock("@/components/import/SIEImportHistory", () =>
  steps.module("sie-history"),
);
vi.mock("@/components/import/BankFileImportHistory", () =>
  steps.module("bank-history"),
);
vi.mock("@/components/import/RegisterImportHistory", () =>
  steps.module("register-history"),
);
vi.mock("@/components/import/UnderlagImportWizard", () =>
  steps.module("underlag"),
);
vi.mock("@/components/import/FullArchiveDialog", () => ({
  FullArchiveDialog: steps.step("archive-dialog"),
}));
vi.mock("@/components/extensions/general/ArcimMigrationWorkspace", () =>
  steps.module("migration"),
);
vi.mock("@/components/extensions/general/MigratedDeductionCard", () =>
  steps.module("deduction-card"),
);
vi.mock("@/components/transactions/BankSyncStatusChip", () =>
  steps.module("sync-chip"),
);
vi.mock("@/components/common/FiscalYearSelector", () => ({
  FiscalYearSelector: steps.step("year-selector"),
}));
vi.mock("@/extensions/general/cloud-backup/components/CloudBackupCard", () =>
  steps.module("cloud-backup"),
);
vi.mock("@/lib/extensions/settings-panel-registry", () => ({
  getSettingsPanel: (id: string) => steps.step(`panel-${id}`),
}));

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
const uploadSIEFile = vi.hoisted(() => vi.fn());
vi.mock("@/lib/import/sie-job-client", () => ({ uploadSIEFile }));
const fetchAccounts = vi.hoisted(() => vi.fn());
vi.mock("@/lib/reference-data/fetchers", () => ({ fetchAccounts }));
const invalidate = vi.hoisted(() => vi.fn());
vi.mock("@/lib/reference-data/invalidate", () => ({
  invalidateReferenceData: invalidate,
}));
const cash = vi.hoisted(() => ({ accounts: [] as object[] }));
vi.mock("@/lib/reference-data/hooks", () => ({
  useCashAccounts: () => ({ cashAccounts: cash.accounts }),
}));
const activeBanks = vi.hoisted(() => vi.fn());
vi.mock("@/lib/banking/active-connections", () => ({
  fetchActiveBankConnections: activeBanks,
}));
vi.mock("@/lib/auth/session-client", () => ({
  fetchSessionUser: async () => ({ id: "user-1" }),
}));
const openPayments = vi.hoisted(() => ({ status: "unavailable" }));
vi.mock("@/components/bank-feed/use-open-payments-availability", () => ({
  useOpenPaymentsAvailability: () => openPayments,
}));
const download = vi.hoisted(() => vi.fn());
vi.mock("@/lib/hooks/use-export-download", () => ({
  useExportDownload: () => ({ pending: false, download }),
}));

const access = vi.hoisted(() => ({
  canWrite: true,
  capability: true,
  isSandbox: false,
  role: "owner",
  company: { id: "c1" },
}));
vi.mock("@/contexts/CompanyContext", () => ({
  useCompany: () => access,
  useCapability: () => access.capability,
}));
vi.mock("@/lib/hooks/use-can-write", () => ({
  useCanWrite: () => ({ canWrite: access.canWrite }),
}));

const nav = vi.hoisted(() => {
  const state = { params: new URLSearchParams(), replaced: [] as string[] };
  const listeners = new Set<() => void>();
  const go = (href: string) => {
    state.params = new URLSearchParams(href.split("?")[1] ?? "");
    for (const listener of listeners) listener();
  };
  const router = {
    push: go,
    replace: (href: string) => {
      state.replaced.push(href);
      go(href);
    },
  };
  return { state, listeners, router };
});
vi.mock("@/lib/navigation/app-router", () => ({
  useAppRouter: () => nav.router,
}));
vi.mock("@/lib/navigation/use-search-params", () => ({
  useSearchParams: () =>
    useSyncExternalStore(
      (listener) => {
        nav.listeners.add(listener);
        return () => nav.listeners.delete(listener);
      },
      () => nav.state.params,
    ),
}));

const t = sv.import;
const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });
let answers: Record<string, () => Response>;

beforeEach(() => {
  Object.assign(access, {
    canWrite: true,
    capability: true,
    isSandbox: false,
    role: "owner",
  });
  openPayments.status = "unavailable";
  cash.accounts = [];
  nav.state.params = new URLSearchParams();
  nav.state.replaced = [];
  window.history.replaceState(null, "", "/import");
  for (const name of Object.keys(steps.props)) delete steps.props[name];
  Element.prototype.scrollIntoView = vi.fn();
  activeBanks.mockReset().mockResolvedValue([]);
  uploadSIEFile.mockReset().mockResolvedValue("c1/sie.se");
  fetchAccounts.mockReset().mockResolvedValue([]);
  invalidate.mockReset().mockResolvedValue(undefined);
  download.mockReset();
  answers = {
    "/import/bank-file/check-duplicates": () =>
      json({ data: { duplicate_row_indexes: [1] } }),
  };
  apiFetch.mockReset();
  apiFetch.mockImplementation(async (path: string) => {
    const answer = answers[path];
    if (!answer) throw new Error(`unexpected ${path}`);
    return answer();
  });
});
afterEach(() => {
  for (const close of document.querySelectorAll<HTMLElement>("[toast-close]"))
    fireEvent.click(close);
  cleanup();
});

async function show(search = "") {
  nav.state.params = new URLSearchParams(search);
  const Page = Route.options.component as React.ComponentType & {
    preload?: () => Promise<unknown>;
  };
  await Page.preload?.();
  await act(async () => {
    render(
      <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
        <Page />
        <Toaster />
      </IntlProvider>,
    );
  });
}

const step = async (name: string): Promise<Props> => {
  await screen.findByTestId(name);
  return steps.props[name];
};
const call = async (name: string, handler: string, ...args: unknown[]) => {
  const props = await step(name);
  await act(async () => {
    await props[handler](...args);
  });
};
const button = (name: string | RegExp) =>
  screen.getByRole<HTMLButtonElement>("button", { name });
const click = async (name: string | RegExp) =>
  act(async () => {
    fireEvent.click(button(name));
  });
const posted = (path: string) =>
  apiFetch.mock.calls
    .filter(([p]) => p === path)
    .map(([, init]) =>
      init.body instanceof FormData
        ? Object.fromEntries(init.body.entries())
        : JSON.parse(init.body),
    );
const pageText = () =>
  (document.body.textContent ?? "").replace(/[\s\u00a0]+/g, " ");

describe("/import", () => {
  it("is a route", () => {
    expect(createRouter({ routeTree }).routesByPath["/import"]).toBeTruthy();
  });

  describe("the choices", () => {
    it("opens each way in from its row", async () => {
      const opened: [string, string][] = [
        [`Öppna: ${t.psd2_title}`, "panel-enable-banking"],
        [`Öppna: ${t.stripe_title}`, "panel-stripe"],
        [`Öppna: ${t.woocommerce_title}`, "panel-woocommerce"],
        [`Öppna: ${t.shopify_title}`, "panel-shopify"],
        [`Öppna: ${t.zettle_title}`, "panel-zettle"],
        [`Öppna: ${t.migration_title}`, "migration"],
        [`Importera: ${t.kustom_title}`, "kustom"],
        [`Importera: ${t.bankfile_title}`, "bank-upload"],
        [`Importera: ${t.skattekonto_title}`, "skv-upload"],
        [`Importera: ${t.csv_data_title}`, "ob-upload"],
        [`Importera: ${t.sie_title}`, "sie-upload"],
      ];
      await show();
      for (const [row, content] of opened) {
        await click(row);
        await step(content);
        await click(t.back_to_choices);
      }
      await click(`Importera: ${t.underlag_title}`);
      await call("underlag", "onBack");
      expect(button(`Importera: ${t.sie_title}`)).toBeTruthy();
    });

    it("hands the migration wizard the signed-in user", async () => {
      await show("mode=migration&provider=fortnox");
      await step("migration");
      await waitFor(() =>
        expect(steps.props.migration).toEqual({
          userId: "user-1",
          initialProvider: "fortnox",
        }),
      );
    });

    it("locks every import for a read-only member, not the history", async () => {
      access.canWrite = false;
      await show("mode=sie");
      expect(screen.queryByTestId("sie-upload")).toBeNull();
      expect(button(`Importera: ${t.sie_title}`).disabled).toBe(true);
      expect(button(`Öppna: ${t.psd2_title}`).disabled).toBe(true);
      expect(button(`Öppna: ${t.history_title}`).disabled).toBe(false);
    });

    it("keeps external connections out of the sandbox, not the files", async () => {
      access.isSandbox = true;
      await show("migration=fortnox");
      expect(screen.queryByTestId("migration")).toBeNull();
      cleanup();
      await show("mode=migration");
      expect(screen.queryByTestId("migration")).toBeNull();
      expect(pageText()).toContain(t.sandbox_disabled);
      for (const title of [
        t.psd2_title,
        t.stripe_title,
        t.woocommerce_title,
        t.shopify_title,
        t.zettle_title,
        t.migration_title,
      ])
        expect(button(`Öppna: ${title}`).disabled).toBe(true);
      expect(button(`Importera: ${t.sie_title}`).disabled).toBe(false);
    });

    it("says that bank sync needs a subscription", async () => {
      access.capability = false;
      await show();
      expect(pageText()).toContain(t.psd2_requires_subscription);
      expect(pageText()).not.toContain(t.psd2_recommended);
    });

    it("sends the bank connection to settings where Open Payments reads the bank", async () => {
      openPayments.status = "available";
      await show("mode=psd2");
      expect(nav.state.replaced).toEqual(["/settings/banking"]);
    });

    it("drops the deep link from the address on the way back", async () => {
      await show("mode=csv_data&entity=customers&view=import");
      const flow = await step("register-flow");
      expect(flow.entity).toBe("customers");
      await call("register-flow", "onBack");
      expect(nav.state.replaced).toEqual(["/import?view=import"]);
      expect(button(`Importera: ${t.csv_data_title}`)).toBeTruthy();
    });

    it("opens the history a link asks for and switches its kind", async () => {
      await show("history=sie");
      await step("sie-history");
      await waitFor(() =>
        expect(Element.prototype.scrollIntoView).toHaveBeenCalled(),
      );
      await act(async () => {
        fireEvent.click(screen.getByText(t.history_kind_bank));
      });
      await step("bank-history");
      await act(async () => {
        fireEvent.click(screen.getByText(t.history_kind_register));
      });
      await step("register-history");
    });
  });

  describe("the exports", () => {
    it("keeps the tab in the address and offers the archive to owners and admins", async () => {
      access.role = "member";
      await show();
      await act(async () => {
        fireEvent.click(screen.getByText(t.tab_export));
      });
      expect(nav.state.replaced).toEqual(["/import?view=export"]);
      expect(button(`Exportera: ${t.export_sie_title}`)).toBeTruthy();
      expect(
        screen.queryByRole("button", {
          name: `Exportera: ${t.export_archive_title}`,
        }),
      ).toBeNull();
      cleanup();
      access.role = "admin";
      await show("view=export");
      await click(`Exportera: ${t.export_archive_title}`);
      expect(steps.props["archive-dialog"].open).toBe(true);
    });

    it("downloads the SIE file of the chosen year", async () => {
      window.history.replaceState(null, "", "/import#sie-export");
      await show();
      expect(button(t.export_sie_button).disabled).toBe(true);
      await call("year-selector", "onChange", "fp1");
      await click(t.export_sie_button);
      await act(async () => {
        fireEvent.click(
          screen.getByLabelText(t.export_sie_exclude_closing_label),
        );
        fireEvent.click(screen.getByLabelText(t.export_sie_cp437_label));
      });
      await click(t.export_sie_button);
      expect(
        download.mock.calls.map(([url]) => url.split("/reports/")[1]),
      ).toEqual([
        "sie-export?period_id=fp1&exclude_closing=true",
        "sie-export?period_id=fp1&encoding=cp437",
      ]);
      expect(download.mock.calls[0][0]).not.toContain("/api/reports");
    });

    it("folds the cloud backup open from its link", async () => {
      window.history.replaceState(null, "", "/import#cloud-backup");
      await show();
      await step("cloud-backup");
    });
  });

  describe("a bank file", () => {
    const file = new File([new Uint8Array([0x4b, 0xf6, 0x70])], "bank.csv");
    const parsed = (over: object = {}, data: object = {}) => ({
      data: {
        parse_result: {
          format: "seb",
          format_name: "SEB",
          transactions: [
            {
              date: "2026-11-02",
              description: "Köp",
              amount: 349,
              currency: "SEK",
            },
            {
              date: "2026-11-03",
              description: "Köp två",
              amount: 100,
              currency: "SEK",
            },
          ],
          date_from: null,
          date_to: null,
          issues: [],
          stats: {
            total_rows: 2,
            parsed_rows: 2,
            skipped_rows: 0,
            total_income: 449,
            total_expenses: 0,
          },
          account: { iban: "SE1" },
          ...over,
        },
        detected_format: "seb",
        detected_format_name: "SEB",
        file_hash: "h1",
        filename: "bank.csv",
        account_match: { ledger_account: "1931", ledger_accounts: ["1931"] },
        ...data,
      },
    });

    it("goes from the file through the preview to the booked rows", async () => {
      answers["/import/bank-file/parse"] = () => json(parsed());
      answers["/import/bank-file/execute"] = () =>
        json({ data: { imported: 2 } });
      activeBanks.mockResolvedValue([
        { bank_name: "SEB" },
        { bank_name: "SEB" },
        { bank_name: null },
      ]);
      await show("mode=bank");
      await call("bank-upload", "onFileSelect", file, "seb");
      expect(activeBanks).toHaveBeenCalledWith("c1");
      expect(pageText()).toContain("SEB");
      expect(pageText()).not.toContain("SEB, SEB");
      expect(posted("/import/bank-file/parse")[0].format).toBe("seb");
      const preview = await step("bank-preview");
      expect(preview.duplicateInfo).toEqual({
        duplicate_row_indexes: [1],
        duplicate_count: 1,
      });
      expect(
        posted("/import/bank-file/check-duplicates")[0].settlement_account,
      ).toBe("1931");
      await call("bank-preview", "onContinue");
      expect((await step("bank-confirm")).accountMatch.ledger_account).toBe(
        "1931",
      );
      await call("bank-confirm", "onExecute", {
        skip_duplicates: true,
        auto_categorize: false,
        settlement_account: "1931",
      });
      expect(posted("/import/bank-file/execute")).toEqual([
        {
          transactions: parsed().data.parse_result.transactions,
          format: "seb",
          filename: "bank.csv",
          file_hash: "h1",
          account: { iban: "SE1" },
          skip_duplicates: true,
          auto_categorize: false,
          settlement_account: "1931",
        },
      ]);
      expect((await step("bank-result")).result).toEqual({ imported: 2 });
      expect(pageText()).toContain("2 transaktioner importerades");
    });

    it("maps the columns of an unknown CSV in the text its bytes hold", async () => {
      answers["/import/bank-file/parse"] = () =>
        json(parsed({ format: "generic_csv", transactions: [] }));
      await show("mode=bank");
      await call("bank-upload", "onFileSelect", file);
      expect((await step("bank-mapping")).rawFileContent).toBe("Köp");
      expect(apiFetch).toHaveBeenCalledTimes(1);
    });

    it("shows an Excel file as the text the API read", async () => {
      answers["/import/bank-file/parse"] = () =>
        json(
          parsed(
            { format: "generic_csv", transactions: [] },
            { file_content: "Datum;Belopp" },
          ),
        );
      await show("mode=bank");
      await call("bank-upload", "onFileSelect", file);
      expect((await step("bank-mapping")).rawFileContent).toBe("Datum;Belopp");
    });

    it("turns a card statement to the company's side before anything lands", async () => {
      cash.accounts = [
        { id: "card1", name: "Kortet", ledger_account: "2890", kind: "card" },
      ];
      answers["/import/bank-file/parse"] = () => json(parsed());
      await show("mode=bank&account=card1");
      await call("bank-upload", "onFileSelect", file);
      const preview = await step("bank-preview");
      const amounts = (props: Props) =>
        props.parseResult.transactions.map((r: Props) => r.amount);
      expect(preview.card).toEqual({ name: "Kortet", ledger_account: "2890" });
      expect(preview.cardSignsFlipped).toBe(true);
      expect(amounts(preview)).toEqual([-349, -100]);
      await call("bank-preview", "onCardSignsFlippedChange", false);
      expect(amounts(steps.props["bank-preview"])).toEqual([349, 100]);
      expect(
        posted("/import/bank-file/check-duplicates").map((body) => [
          body.settlement_account,
          body.transactions[0].amount,
        ]),
      ).toEqual([
        ["2890", -349],
        ["2890", 349],
      ]);
    });

    it("says why a file was refused", async () => {
      const refuse = (code: string, details?: object) => {
        answers["/import/bank-file/parse"] = () =>
          json({ error: { code, message: "Nej", details } }, 409);
      };
      await show("mode=bank");
      refuse("BANK_FILE_DUPLICATE", {
        importedAt: "2026-11-02",
        importedCount: 12,
      });
      await call("bank-upload", "onFileSelect", file);
      expect(steps.props["bank-upload"].errorTitle).toBe(
        "Filen är redan importerad",
      );
      expect(steps.props["bank-upload"].error).toContain(
        "2026-11-02 (12 transaktioner)",
      );
      refuse("BANK_FILE_SKATTEKONTO_DETECTED");
      await call("bank-upload", "onFileSelect", file);
      expect(steps.props["bank-upload"]).toMatchObject({
        skattekontoDetected: true,
        error: null,
      });
      answers["/import/bank-file/parse"] = () =>
        json(
          parsed({
            transactions: [],
            issues: [
              { row: 3, message: "Ogiltigt datum" },
              { row: 0, message: "Kolumn saknas" },
            ],
          }),
        );
      await call("bank-upload", "onFileSelect", file);
      expect(steps.props["bank-upload"].error).toBe(
        "Rad 3: Ogiltigt datum Kolumn saknas",
      );
      refuse("BANK_FILE_DEPOSIT_SPEC_DETECTED");
      await call("bank-upload", "onFileSelect", file);
      expect((await step("deposit-spec")).file).toBe(file);
      expect(screen.queryByTestId("bank-upload")).toBeNull();
    });
  });

  describe("a skattekonto file", () => {
    it("previews the statement and imports its rows", async () => {
      const row = {
        transaktionsdatum: "2026-11-12",
        transaktionstext: "Moms",
        belopp: -100,
      };
      answers["/import/skattekonto-file/parse"] = () =>
        json({
          data: {
            parse_result: {
              variant: "csv",
              closing_saldo: 50,
              rows: [{ ...row, raw_line: "x" }],
            },
            file_hash: "h2",
            filename: "skv.csv",
            duplicate_row_indexes: [0],
            org_number_mismatch: true,
          },
        });
      answers["/import/skattekonto-file/execute"] = () =>
        json({ data: { imported: 1, duplicates: 0, promoted: 0, errors: 0 } });
      await show("mode=skattekonto");
      await call("skv-upload", "onFileSelect", new File(["x"], "skv.csv"));
      expect(await step("skv-preview")).toMatchObject({
        duplicateIndexes: [0],
        promotionIndexes: [],
        orgNumberMismatch: true,
      });
      await call("skv-preview", "onExecute");
      expect(posted("/import/skattekonto-file/execute")).toEqual([
        {
          rows: [row],
          filename: "skv.csv",
          file_hash: "h2",
          variant: "csv",
          closing_saldo: 50,
        },
      ]);
      expect((await step("skv-result")).result.imported).toBe(1);
    });

    it("titles a file that is already imported", async () => {
      answers["/import/skattekonto-file/parse"] = () =>
        json(
          { error: { code: "SKATTEKONTO_FILE_DUPLICATE", message: "Redan" } },
          409,
        );
      await show("mode=skattekonto");
      await call("skv-upload", "onFileSelect", new File(["x"], "skv.csv"));
      expect(steps.props["skv-upload"].errorTitle).toBe(
        t.skattekonto_duplicate_file_title,
      );
    });
  });

  describe("a SIE file", () => {
    const file = new File(["#FLAGGA 0"], "bok.se");
    const mapping = (sourceAccount: string, over: object = {}) => ({
      sourceAccount,
      sourceName: `Konto ${sourceAccount}`,
      targetAccount: sourceAccount,
      targetName: `Konto ${sourceAccount}`,
      confidence: 1,
      matchType: "exact",
      isOverride: false,
      ...over,
    });
    const parsed = (over: object = {}) => ({
      parsed: {
        header: {},
        accounts: [],
        issues: [],
        stats: { totalAccounts: 2, totalVouchers: 5 },
      },
      preview: {
        mappingStatus: { total: 2, mapped: 2, unmapped: 0, lowConfidence: 0 },
      },
      mappings: [mapping("1930"), mapping("1940")],
      ...over,
    });
    const options = {
      createFiscalPeriod: true,
      voucherSeries: "C",
      openingBalanceSeries: "IB",
    };
    const toPreview = async (body: object) => {
      answers["/import/sie/parse"] = () => json(body);
      answers["/import/sie/execute"] = () =>
        json({ data: { importId: "job1" } });
      await show("mode=sie");
      await call("sie-upload", "onFileSelect", file);
      return step("sie-preview");
    };
    const executed = () => {
      const [form] = posted("/import/sie/execute");
      return {
        ...form,
        mappings: JSON.parse(form.mappings),
        options: JSON.parse(form.options),
      };
    };

    it("goes straight to the review when every account is mapped, then follows the job", async () => {
      await toPreview(parsed());
      expect(posted("/import/sie/parse")).toEqual([
        { storagePath: "c1/sie.se", filename: "bok.se" },
      ]);
      await call("sie-preview", "onContinue");
      expect((await step("sie-review")).blocked).toBe(false);
      expect(screen.queryByTestId("existing-year")).toBeNull();
      await call("sie-review", "onExecute", options);
      const sent = executed();
      expect(sent.storagePath).toBe("c1/sie.se");
      expect(sent.mappings).toHaveLength(2);
      expect(sent.options).toEqual({ ...options, onExistingPeriod: "block" });
      expect(nav.state.replaced.at(-1)).toBe("/import?mode=sie&job=job1");
      expect((await step("sie-job")).importId).toBe("job1");
    });

    it("shows a finished job's result", async () => {
      await show("mode=sie&job=job1");
      await call("sie-job", "onCompleted", { success: true });
      expect((await step("sie-result")).result).toEqual({ success: true });
      expect(invalidate).toHaveBeenCalledWith([
        "ref:accounts",
        "ref:fiscal-periods",
      ]);
    });

    it("adds to a year that is imported only once its plan allows it", async () => {
      await toPreview(
        parsed({ existingImport: { id: "old1" }, appendOnly: true }),
      );
      await call("sie-preview", "onContinue");
      expect((await step("sie-review")).blocked).toBe(true);
      expect(await step("existing-year")).toMatchObject({
        mode: "append",
        appendOnly: true,
        storagePath: "c1/sie.se",
        filename: "bok.se",
      });
      await call("existing-year", "onPlan", { refusal: { code: "X" } });
      expect(steps.props["sie-review"].blocked).toBe(true);
      await call("existing-year", "onPlan", { refusal: null });
      expect(steps.props["sie-review"].blocked).toBe(false);
      await call("existing-year", "onSeriesMapChange", { A: "D" });
      await call("existing-year", "onIncludePossibleDuplicatesChange", true);
      await call("sie-review", "onExecute", options);
      expect(executed().options).toEqual({
        createFiscalPeriod: true,
        openingBalanceSeries: "IB",
        onExistingPeriod: "append",
        includePossibleDuplicates: true,
        seriesMap: { A: "D" },
      });
    });

    it("replaces the earlier import when that is chosen", async () => {
      await toPreview(parsed({ existingImport: { id: "old1" } }));
      await call("sie-preview", "onContinue");
      await call("existing-year", "onModeChange", "replace");
      expect(steps.props["sie-review"]).toMatchObject({
        blocked: false,
        replacingImportId: "old1",
      });
      await call("sie-review", "onExecute", options);
      expect(executed().options).toEqual({
        ...options,
        onExistingPeriod: "replace",
        supersedesImportId: "old1",
      });
    });

    it("leaves out the accounts the file never uses", async () => {
      const body = parsed();
      Object.assign(body.preview, {
        unusedAccounts: [{ number: "1940", name: "Övrigt" }],
        chart: { existing: 9 },
        chartUsedOnly: { existing: 4 },
      });
      const preview = await toPreview(body);
      expect(preview.onlyUsedAccounts).toMatchObject({
        on: false,
        unused: 1,
        own: 0,
        total: 2,
      });
      await act(async () => preview.onlyUsedAccounts.onChange(true));
      expect(steps.props["sie-preview"].preview).toMatchObject({
        chart: { existing: 4 },
        mappingStatus: { total: 1 },
      });
      await call("sie-preview", "onContinue");
      await call("sie-review", "onExecute", options);
      expect(executed().mappings.map((m: Props) => m.sourceAccount)).toEqual([
        "1930",
      ]);
      expect(executed().options.onlyUsedAccounts).toBe(true);
    });

    it("creates the missing accounts and maps them to themselves", async () => {
      const preview = await toPreview(
        parsed({
          preview: {
            mappingStatus: {
              total: 2,
              mapped: 1,
              unmapped: 1,
              lowConfidence: 0,
            },
            chart: { existing: 1 },
          },
          mappings: [
            mapping("1930"),
            mapping("1945", {
              targetAccount: "",
              targetName: "",
              confidence: 0,
            }),
          ],
        }),
      );
      expect(preview.missingAccounts).toEqual([
        { number: "1945", name: "Konto 1945" },
      ]);
      answers["/import/sie/create-accounts"] = () => json({ created: 1 });
      await call("sie-preview", "onCreateAccounts");
      expect(posted("/import/sie/create-accounts")).toEqual([
        { accounts: [{ number: "1945", name: "Konto 1945" }] },
      ]);
      expect(invalidate).toHaveBeenCalledWith("ref:accounts");
      expect(steps.props["sie-preview"]).toMatchObject({
        missingAccounts: [],
        preview: {
          mappingStatus: { mapped: 2, unmapped: 0 },
          chart: { existing: 2 },
        },
      });
    });

    it("takes an account through the mapping step", async () => {
      await toPreview(
        parsed({
          mappings: [mapping("1945", { targetAccount: "", targetName: "" })],
        }),
      );
      await call("sie-preview", "onContinue");
      await call("sie-mapping", "onMappingChange", "1945", "1940", "Övrigt");
      expect(steps.props["sie-mapping"].mappings[0]).toMatchObject({
        targetAccount: "1940",
        targetName: "Övrigt",
      });
      await call(
        "sie-mapping",
        "onSourceChartSelected",
        new File(["inget kontoplansformat"], "plan.csv"),
      );
      expect(steps.props["sie-mapping"].sourceChart.notices.length).toBe(1);
      expect(steps.props["sie-mapping"].sourceChart.summary.formatLabel).toBe(
        null,
      );
      await call("sie-mapping", "onContinue");
      await step("sie-review");
    });

    it("offers the earlier import of a file it has seen, and says what a broken one holds", async () => {
      answers["/import/sie/parse"] = () =>
        json(
          {
            error: {
              code: "SIE_DUPLICATE_FILE",
              message: "Filen är redan importerad.",
              details: { importId: "old1" },
            },
          },
          409,
        );
      await show("mode=sie");
      await call("sie-upload", "onFileSelect", file);
      expect(steps.props["sie-upload"]).toMatchObject({
        errorType: "duplicate",
        duplicateImportId: "old1",
      });
      answers["/import/sie/parse"] = () =>
        json(
          {
            error: {
              code: "SIE_PARSE_VALIDATION_FAILED",
              message: "Filen har fel.",
              details: { errors: ["Obalans i A1"], warnings: ["Saknar #RAR"] },
            },
          },
          400,
        );
      await call("sie-upload", "onFileSelect", file);
      expect(steps.props["sie-upload"]).toMatchObject({
        errorType: "validation",
        validationErrors: ["Obalans i A1"],
        validationWarnings: ["Saknar #RAR"],
      });
    });

    it("keeps the review open with the reason when the import is refused", async () => {
      await toPreview(parsed());
      await call("sie-preview", "onContinue");
      answers["/import/sie/execute"] = () =>
        json({ error: { code: "X", message: "Perioden är låst." } }, 409);
      await call("sie-review", "onExecute", options);
      expect(steps.props["sie-review"].error).toContain("Perioden är låst.");
    });

    it("undoes an import as a job of its own", async () => {
      answers["/import/sie/old1/action"] = () => json({ data: {} });
      await show("mode=sie&job=old1");
      await call("sie-job", "onCompleted", { success: true });
      await call("sie-result", "onUndo", "old1");
      expect(posted("/import/sie/old1/action")).toEqual([{ action: "undo" }]);
      await step("sie-job");
    });

    it("comes back to the same file after the opening balances by hand", async () => {
      await toPreview(parsed());
      await call("sie-preview", "onOpenManualOpeningBalances");
      answers["/import/opening-balance/parse"] = () => json({ data: OPENING });
      answers["/import/opening-balance/execute"] = () =>
        json({ data: { success: true, lines_created: 2 } });
      await call("ob-upload", "onFileSelect", new File(["x"], "ib.csv"));
      await call("ob-edit", "onContinue", ROWS);
      await call("ob-period", "onExecute", "fp1", false);
      await call("ob-result", "onResumeSieImport");
      await step("sie-preview");
      expect(uploadSIEFile.mock.calls).toEqual([[file], [file]]);
    });
  });

  describe("opening balances", () => {
    it("asks for the columns only when the detection is unsure", async () => {
      answers["/import/opening-balance/parse"] = () =>
        json({
          data: { ...OPENING, detected_columns: { confidence: 0.5 } },
        });
      await show("mode=csv_data");
      await call("ob-upload", "onFileSelect", new File(["x"], "ib.csv"));
      await step("ob-mapping");
      const columns = { account_number_col: 0, confidence: 1 };
      await call("ob-mapping", "onConfirm", columns);
      expect(
        JSON.parse(posted("/import/opening-balance/parse")[1].column_overrides),
      ).toEqual(columns);
      expect((await step("ob-edit")).notices).toHaveLength(1);
    });

    it("points a bank statement to the bank importer", async () => {
      answers["/import/opening-balance/parse"] = () =>
        json({
          data: { ...OPENING, rows: [], detected_bank_format: "Swedbank" },
        });
      await show("mode=csv_data");
      await call("ob-upload", "onFileSelect", new File(["x"], "ib.csv"));
      const upload = steps.props["ob-upload"];
      expect(upload.error).toContain("kontoutdrag från Swedbank");
      await act(async () => upload.errorAction.onClick());
      await step("bank-upload");
    });

    it("books the balances, and replaces booked ones only once confirmed", async () => {
      answers["/import/opening-balance/parse"] = () => json({ data: OPENING });
      answers["/import/opening-balance/correct"] = () =>
        json({ data: { success: true, lines_created: 2 } });
      await show("mode=csv_data");
      await call("ob-upload", "onFileSelect", new File(["x"], "ib.csv"));
      await call("ob-edit", "onContinue", ROWS);
      const period = await step("ob-period");
      let run: Promise<void> | undefined;
      await act(async () => {
        run = period.onExecute("fp1", true);
      });
      await click("Avbryt");
      await act(async () => run);
      expect(posted("/import/opening-balance/correct")).toEqual([]);
      await act(async () => {
        run = steps.props["ob-period"].onExecute("fp1", true);
      });
      await click("Ersätt");
      await act(async () => run);
      expect(posted("/import/opening-balance/correct")).toEqual([
        {
          fiscal_period_id: "fp1",
          lines: [
            { account_number: "1930", debit_amount: 100, credit_amount: 0 },
            { account_number: "2099", debit_amount: 0, credit_amount: 100 },
          ],
        },
      ]);
      expect((await step("ob-result")).onResumeSieImport).toBeUndefined();
    });
  });
});

const ROWS = [
  {
    id: "1",
    account_number: "1930",
    account_name: "Bank",
    debit_amount: 100,
    credit_amount: 0,
  },
  {
    id: "2",
    account_number: "2099",
    account_name: "Årets resultat",
    debit_amount: 0,
    credit_amount: 100,
  },
];
const OPENING = {
  detected_columns: { confidence: 0.9 },
  headers: [],
  preview_rows: [],
  rows: ROWS,
  warnings: ["Rad 4 hoppades över"],
  detected_bank_format: null,
};
