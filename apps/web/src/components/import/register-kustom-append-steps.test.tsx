// @vitest-environment jsdom
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import type { ReactElement, ReactNode } from "react";
import { IntlProvider } from "use-intl";
import {
  afterEach,
  beforeAll,
  beforeEach,
  describe,
  expect,
  it,
  vi,
} from "vitest";
import type { SIEAppendPlan } from "@/lib/import/sie-append";
import sv from "@/messages/sv.json";
import BankDepositSpecStep from "./BankDepositSpecStep";
import KustomSettlementImport from "./KustomSettlementImport";
import { RegisterActionsMenu } from "./RegisterActionsMenu";
import RegisterImportFlow from "./RegisterImportFlow";
import { SIEExistingYearChoice } from "./SIEExistingYearChoice";

// Accounted has no component tests for these; the cases pin what each sends and decides itself.

const state = vi.hoisted(() => ({
  apiFetch: vi.fn(),
  toast: vi.fn(),
  download: vi.fn(),
  canWrite: true,
}));

vi.mock("@/lib/extensions/api-fetch", () => ({
  apiFetch: state.apiFetch,
  apiFetcher: state.apiFetch,
}));
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast: state.toast }),
}));
vi.mock("@/lib/hooks/use-can-write", () => ({
  useCanWrite: () => ({ canWrite: state.canWrite }),
}));
vi.mock("@/lib/hooks/use-export-download", () => ({
  useExportDownload: () => ({ pending: false, download: state.download }),
}));
vi.mock("@/lib/api-base-url", () => ({
  apiUrl: (path: string) => `https://api.test${path}`,
}));
vi.mock("@/components/auth/HrefLink", () => ({
  Link: ({
    href,
    children,
    ...rest
  }: {
    href: string;
    children: ReactNode;
  }) => (
    <a href={href} {...rest}>
      {children}
    </a>
  ),
}));

beforeAll(() => {
  Element.prototype.hasPointerCapture ??= () => false;
  Element.prototype.scrollIntoView ??= () => {};
  globalThis.ResizeObserver ??= class {
    observe() {}
    unobserve() {}
    disconnect() {}
  };
});
beforeEach(() => {
  state.canWrite = true;
});
afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

const texts = sv.import;
const wrap = (element: ReactElement) => (
  <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
    {element}
  </IntlProvider>
);
const show = (element: ReactElement) => render(wrap(element));
const page = () =>
  (document.body.textContent ?? "").replace(/[\u00a0\u202f]/g, " ");
const answer = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });
const press = (name: string | RegExp) =>
  fireEvent.click(screen.getByRole("button", { name }));
const pick = (container: HTMLElement, file: File) =>
  fireEvent.change(container.querySelector("input") as HTMLInputElement, {
    target: { files: [file] },
  });
const sentForm = (call: number) =>
  state.apiFetch.mock.calls[call][1].body as FormData;
const sentJson = (call: number) =>
  JSON.parse(state.apiFetch.mock.calls[call][1].body as string);

describe("BankDepositSpecStep", () => {
  const file = new File(["01BGMAX"], "bgmax.txt");
  const summary = {
    filename: "bgmax.txt",
    date_from: "2026-03-02",
    date_to: "2026-03-05",
    rejected_deposits: 0,
    applied: false,
    deposits: 2,
    payments: 5,
    matched_deposits: 1,
    matched_payments: 3,
    suggested_payments: 0,
    ready_rows: 0,
    booked_rows: 0,
    no_row: 1,
    ambiguous: 0,
    outcomes: [
      { date: "2026-03-02", amount: 1000, status: "matched" },
      { date: "2026-03-05", amount: 250.5, status: "no_row" },
    ],
  };

  it("previews on arrival and attaches only on the click", async () => {
    state.apiFetch
      .mockResolvedValueOnce(answer({ data: summary }))
      .mockResolvedValueOnce(
        answer({
          data: { ...summary, applied: true, booked_rows: 1, ready_rows: 0 },
        }),
      );
    show(<BankDepositSpecStep file={file} onNewImport={() => {}} />);
    await screen.findByText(/3 inbetalningar kan kopplas till 1 bankrad/);
    expect(state.apiFetch.mock.calls[0][0]).toBe(
      "/import/bank-file/deposit-specification",
    );
    expect(sentForm(0).get("apply")).toBe("false");
    expect((sentForm(0).get("file") as File).name).toBe("bgmax.txt");
    expect(page()).toContain(texts.bgmax_no_row);
    expect(page()).toContain("250,50");
    expect(page()).not.toContain("1 000");

    press(texts.bgmax_apply);
    await screen.findByText(texts.bgmax_result_title);
    expect(state.apiFetch).toHaveBeenCalledTimes(2);
    expect(sentForm(1).get("apply")).toBe("true");
    expect(page()).toContain("1 bankrad bokfördes");
    expect(page()).not.toContain("kan matchas under Transaktioner");
    expect(
      screen
        .getByRole("link", { name: texts.bgmax_result_link })
        .getAttribute("href"),
    ).toBe("/transactions");
    expect(
      screen.queryByRole("button", { name: texts.bgmax_apply }),
    ).toBeNull();
  });

  it("offers nothing to attach when no deposit has a bank row", async () => {
    state.apiFetch.mockResolvedValue(
      answer({
        data: { ...summary, matched_deposits: 0, matched_payments: 0 },
      }),
    );
    show(<BankDepositSpecStep file={file} onNewImport={() => {}} />);
    await screen.findByText(texts.bgmax_preview_none);
    expect(
      screen.queryByRole("button", { name: texts.bgmax_apply }),
    ).toBeNull();
  });

  it("says why the file was refused", async () => {
    state.apiFetch.mockResolvedValue(
      answer({ error: { code: "X", message: "Filen är trasig" } }, 400),
    );
    show(<BankDepositSpecStep file={file} onNewImport={() => {}} />);
    await screen.findByText("Filen är trasig");
    expect(page()).toContain(texts.bgmax_error_title);
  });
});

describe("KustomSettlementImport", () => {
  const result = {
    payout: {
      reference: "R1",
      merchantId: "M1",
      payoutDate: "2026-04-10",
      currency: "SEK",
      sales: 1000,
      returns: 100,
      reversals: 0,
      fees: 30,
      feeVat: 7.5,
      holdback: 0,
      release: 0,
      other: 0,
      settlement: 862.5,
    },
    sales: 4,
    refunds: 1,
    inserted: 5,
    updated: 0,
    unchanged: 0,
    frozen_flagged: 0,
    sales_held: 2,
    returns_held: 0,
    returns_left_out: { count: 0, total: 0 },
  };

  it("turns another file type away without sending it", () => {
    const { container } = show(<KustomSettlementImport />);
    pick(container, new File(["x"], "rapport.xlsx"));
    expect(page()).toContain(texts.kustom_file_type);
    expect(state.apiFetch).not.toHaveBeenCalled();
  });

  it("shows the payout's terms with the sign each has, and hides the zero ones", async () => {
    state.apiFetch.mockResolvedValue(answer({ data: result }));
    const { container } = show(<KustomSettlementImport />);
    pick(container, new File(["x"], "Rapport.CSV"));
    await screen.findByText(texts.kustom_result_title);
    expect(state.apiFetch.mock.calls[0][0]).toBe(
      "/webshop-orders/kustom-settlement",
    );
    const terms = [...container.querySelectorAll("dl > div")].map((row) => [
      row.querySelector("dt")?.textContent,
      (row.querySelector("dd")?.textContent ?? "")
        .replace(/[\u00a0\u202f]/g, " ")
        .replace("\u2212", "-"),
    ]);
    expect(terms).toEqual([
      [texts.kustom_payout_sales, "1 000 kr"],
      [texts.kustom_payout_returns, "-100 kr"],
      [texts.kustom_payout_fees, "-30 kr"],
      [texts.kustom_payout_fee_vat, "-7,50 kr"],
      [texts.kustom_payout_settlement, "862,50 kr"],
    ]);
    expect(page()).toContain("2 försäljningar kan inte bokföras automatiskt");
    expect(page()).not.toContain(texts.kustom_payout_reversal_note);

    press(texts.kustom_result_new_import);
    expect(page()).toContain(texts.kustom_upload_title);
  });

  it("shows the route's own reason for a refusal", async () => {
    state.apiFetch.mockResolvedValue(
      answer({ error: { code: "X", message: "Rapporten är tom" } }, 400),
    );
    const { container } = show(<KustomSettlementImport />);
    pick(container, new File(["x"], "r.csv"));
    await screen.findByText("Rapporten är tom");
  });

  it("shows the general sentence when a refusal is not JSON", async () => {
    state.apiFetch.mockResolvedValue(new Response("nope", { status: 418 }));
    const { container } = show(<KustomSettlementImport />);
    pick(container, new File(["x"], "r.csv"));
    await waitFor(() => expect(page()).toContain(texts.kustom_error_title));
    expect(page()).not.toContain(texts.kustom_result_title);
  });
});

describe("RegisterActionsMenu", () => {
  const open = () =>
    fireEvent.keyDown(
      screen.getByRole("button", { name: sv.common.more_options }),
      { key: "Enter" },
    );

  it("opens the wizard on the register and exports it as Excel or CSV", async () => {
    show(<RegisterActionsMenu entity="suppliers" />);
    open();
    const link = await screen.findByRole("menuitem", {
      name: texts.register_import_button,
    });
    expect(link.getAttribute("href")).toContain("suppliers");
    fireEvent.click(
      screen.getByRole("menuitem", { name: texts.register_export_xlsx }),
    );
    expect(state.download).toHaveBeenLastCalledWith(
      "https://api.test/export/suppliers",
      "suppliers.xlsx",
    );
    open();
    fireEvent.click(
      await screen.findByRole("menuitem", { name: texts.register_export_csv }),
    );
    expect(state.download).toHaveBeenLastCalledWith(
      "https://api.test/export/suppliers?format=csv",
      "suppliers.csv",
    );
  });

  it("locks the import for a viewer and leaves the export open", async () => {
    state.canWrite = false;
    show(<RegisterActionsMenu entity="customers" />);
    open();
    const item = await screen.findByRole("menuitem", {
      name: texts.register_import_button,
    });
    expect(item.getAttribute("href")).toBeNull();
    expect(item.getAttribute("aria-disabled")).toBe("true");
    expect(
      screen
        .getByRole("menuitem", { name: texts.register_export_csv })
        .getAttribute("aria-disabled"),
    ).toBeNull();
  });
});

describe("RegisterImportFlow", () => {
  const row = (over: object) => ({
    row_index: 2,
    name: "Acme AB",
    customer_type: "swedish_business",
    customer_type_stated: null,
    country_stated: false,
    customer_number: "17",
    org_number: "556677-8899",
    email: null,
    phone: null,
    address_line1: null,
    address_line2: null,
    postal_code: null,
    city: null,
    country: "SE",
    vat_number: null,
    default_payment_terms: null,
    notes: null,
    is_valid: true,
    validation_errors: [],
    duplicate_match: null,
    possible_duplicate: null,
    ...over,
  });
  const parsed = (rows: object[], confidence = 1) => ({
    data: {
      detected_columns: { name_col: 0, customer_number_col: 1, confidence },
      headers: ["Namn", "Kundnr"],
      preview_rows: [["Acme AB", "17"]],
      rows,
      duplicate_count: 1,
      warnings: [],
    },
  });
  const done = {
    data: {
      success: true,
      created: 1,
      updated: 1,
      skipped: 0,
      failed: 0,
      errors: [],
      warnings: [],
    },
  };
  const matched = row({
    row_index: 3,
    name: "Beta AB",
    duplicate_match: { existing_name: "Beta", matched_by: "name" },
  });
  const upload = async (container: HTMLElement) => {
    await waitFor(() => expect(container.querySelector("input")).toBeTruthy());
    pick(container, new File(["x"], "kunder.csv"));
  };

  it("reviews a well-detected file, then sends the edited rows and the duplicate choice", async () => {
    state.apiFetch
      .mockResolvedValueOnce(answer(parsed([row({}), matched])))
      .mockResolvedValueOnce(answer(done));
    const { container } = show(<RegisterImportFlow entity="customers" />);
    await upload(container);
    const name = await screen.findByDisplayValue("Acme AB");
    expect(state.apiFetch.mock.calls[0][0]).toBe("/import/customers/parse");
    expect(sentForm(0).get("column_overrides")).toBeNull();
    expect(page()).toContain(texts.register_edit.status_new);
    expect(page()).toContain(texts.register_edit.status_skipped);

    fireEvent.change(name, { target: { value: "Acme Nya AB" } });
    fireEvent.click(screen.getByRole("switch"));
    expect(page()).toContain(texts.register_edit.status_updated);
    press("Importera 2 rader");
    await waitFor(() => expect(state.apiFetch).toHaveBeenCalledTimes(2));
    expect(state.apiFetch.mock.calls[1][0]).toBe("/import/customers/execute");
    const sent = sentJson(1);
    expect(sent.update_duplicates).toBe(true);
    expect(sent.rows.map((r: { name: string }) => r.name)).toEqual([
      "Acme Nya AB",
      "Beta AB",
    ]);
    expect(sent.rows[0]).not.toHaveProperty("id");
    expect(sent.rows[0]).not.toHaveProperty("is_valid");
    await waitFor(() =>
      expect(state.toast).toHaveBeenLastCalledWith(
        expect.objectContaining({
          title: texts.register_flow.customers.imported_title,
          variant: "default",
        }),
      ),
    );
  });

  it("asks for the columns when detection is unsure and parses again with them", async () => {
    state.apiFetch
      .mockResolvedValueOnce(answer(parsed([row({})], 0.4)))
      .mockResolvedValueOnce(answer(parsed([row({})], 0.4)));
    const { container } = show(<RegisterImportFlow entity="customers" />);
    await upload(container);
    await screen.findByText(texts.register_column.org_number);
    expect(screen.queryByDisplayValue("Acme AB")).toBeNull();
    const buttons = screen.getAllByRole("button");
    fireEvent.click(buttons[buttons.length - 1]);
    await screen.findByDisplayValue("Acme AB");
    expect(
      JSON.parse(sentForm(1).get("column_overrides") as string),
    ).toMatchObject({
      name_col: 0,
      customer_number_col: 1,
      org_number_col: null,
    });
  });

  it("holds the import back until an invalid row is removed", async () => {
    const bad = row({
      row_index: 4,
      name: "",
      is_valid: false,
      validation_errors: ["Namn saknas"],
    });
    state.apiFetch.mockResolvedValueOnce(answer(parsed([row({}), bad])));
    const { container } = show(<RegisterImportFlow entity="customers" />);
    await upload(container);
    await screen.findByDisplayValue("Acme AB");
    const go = () =>
      screen.getByRole("button", {
        name: /^Importera \d/,
      }) as HTMLButtonElement;
    expect(go().disabled).toBe(true);
    // Invalid rows are listed first.
    const index = screen
      .getAllByRole("textbox")
      .findIndex((input) => (input as HTMLInputElement).value === "");
    fireEvent.click(
      screen.getAllByRole("button", { name: texts.register_edit.delete_row })[
        index
      ],
    );
    expect(go().disabled).toBe(false);
    expect(go().textContent).toContain("Importera 1 rad");
  });

  it("tries a failing batch once more, a refusal not at all", async () => {
    const start = async () => {
      state.apiFetch.mockResolvedValueOnce(answer(parsed([row({})])));
      const { container } = show(<RegisterImportFlow entity="customers" />);
      await upload(container);
      await screen.findByDisplayValue("Acme AB");
    };
    await start();
    state.apiFetch
      .mockResolvedValueOnce(new Response("timeout", { status: 504 }))
      .mockResolvedValueOnce(answer(done));
    press("Importera 1 rad");
    await screen.findByText("Kunder importerade");
    expect(state.apiFetch).toHaveBeenCalledTimes(3);

    cleanup();
    state.apiFetch.mockReset();
    await start();
    state.apiFetch.mockResolvedValueOnce(
      answer({ error: { message_sv: "Ingen behörighet" } }, 403),
    );
    press("Importera 1 rad");
    await screen.findByText("Ingen behörighet");
    expect(state.apiFetch).toHaveBeenCalledTimes(2);
    expect(screen.getByDisplayValue("Acme AB")).toBeTruthy();
  });

  it("stays on the upload when the file has no rows", async () => {
    state.apiFetch.mockResolvedValueOnce(answer(parsed([])));
    const { container } = show(<RegisterImportFlow entity="customers" />);
    await upload(container);
    await screen.findByText(texts.register_flow.customers.no_rows);
    expect(state.toast).not.toHaveBeenCalled();
  });

  it("reads an article file in the browser", async () => {
    const { container } = show(<RegisterImportFlow entity="articles" />);
    await waitFor(() => expect(container.querySelector("input")).toBeTruthy());
    state.apiFetch.mockImplementation(async () =>
      answer({ data: { matches: [null], duplicate_count: 0 } }),
    );
    pick(
      container,
      new File(
        ["Benämning;Artikelnummer;Enhet;Pris;Moms\nSkruv;A1;st;12,50;25\n"],
        "artiklar.csv",
      ),
    );
    await screen.findByDisplayValue("Skruv");
    expect(screen.getByDisplayValue("12.5")).toBeTruthy();
    expect(
      state.apiFetch.mock.calls.filter(([url]) => url.endsWith("/parse")),
    ).toEqual([]);

    fireEvent.change(screen.getByDisplayValue("12.5"), {
      target: { value: "-5" },
    });
    expect(
      (
        screen.getByRole("button", {
          name: /^Importera 1 rad/,
        }) as HTMLButtonElement
      ).disabled,
    ).toBe(true);
  });
});

describe("SIEExistingYearChoice", () => {
  const plan: SIEAppendPlan = {
    fiscalPeriodId: "fp",
    baseImportId: "imp",
    fiscalYear: { start: "2025-01-01", end: "2025-12-31" },
    counts: {
      total: 10,
      present: 6,
      conflicts: 1,
      possibleDuplicates: 1,
      new: 2,
      toAdd: 2,
    },
    vouchers: [
      {
        sourceOrdinal: 1,
        sourceId: "Z1",
        date: "2025-03-01",
        description: "Hyra",
        amount: 5000,
        verdict: "new",
        series: "Z",
        matchedVoucher: null,
        yearEnd: false,
      },
      {
        sourceOrdinal: 2,
        sourceId: "Z2",
        date: "2025-12-31",
        description: "Årets resultat",
        amount: 700,
        verdict: "new",
        series: "Z",
        matchedVoucher: null,
        yearEnd: true,
      },
      {
        sourceOrdinal: 3,
        sourceId: "A3",
        date: "2025-04-01",
        description: "Kaffe",
        amount: 40,
        verdict: "possible_duplicate",
        series: "A",
        matchedVoucher: "A9",
        yearEnd: false,
      },
    ],
    vouchersTruncated: false,
    series: [
      { source: "Z", target: "Z", exists: false, vouchers: 2 },
      { source: "A", target: "A", exists: true, vouchers: 1 },
    ],
    yearSeries: ["A"],
    warnings: ["Kontrollera ingående balans"],
    refusal: null,
  };
  const mappings: never[] = [];
  const seriesMap = {};
  const base = {
    mode: "append" as const,
    onModeChange: vi.fn(),
    appendOnly: false,
    storagePath: "sie/x.se",
    filename: "x.se",
    mappings,
    includePossibleDuplicates: false,
    onIncludePossibleDuplicatesChange: vi.fn(),
    seriesMap,
    onSeriesMapChange: vi.fn(),
    onPlan: vi.fn(),
  };

  it("reads the plan with the same inputs the import runs, and lists it", async () => {
    state.apiFetch.mockResolvedValue(answer({ data: plan }));
    show(<SIEExistingYearChoice {...base} seriesMap={{ Z: "A" }} />);
    await screen.findByText(/2 verifikationer läggs till/);
    expect(state.apiFetch.mock.calls[0][0]).toBe("/import/sie/append-plan");
    const form = sentForm(0);
    expect(form.get("storagePath")).toBe("sie/x.se");
    expect(form.get("filename")).toBe("x.se");
    expect(form.get("mappings")).toBe("[]");
    expect(JSON.parse(form.get("options") as string)).toEqual({
      includePossibleDuplicates: false,
      seriesMap: { Z: "A" },
    });
    expect(base.onPlan).toHaveBeenLastCalledWith(plan);
    expect(page()).toContain(texts.sie_append.verdict_new);
    expect(page()).toContain(texts.sie_append.verdict_year_end);
    expect(page()).toContain("Möjlig dubblett av A9");
    expect(page()).toContain("Serie Z används inte i räkenskapsåret (2");
    expect(page()).not.toContain("Serie A används inte");
    expect(page()).toContain("Kontrollera ingående balans");

    fireEvent.click(screen.getByRole("switch"));
    expect(base.onIncludePossibleDuplicatesChange).toHaveBeenCalledWith(true);
  });

  it("shows a refusal in place of the summary", async () => {
    state.apiFetch.mockResolvedValue(
      answer({
        data: {
          ...plan,
          refusal: {
            code: "SIE_IMPORT_APPEND_CONFLICT",
            message: "A3 har annat innehåll",
            details: {},
          },
        },
      }),
    );
    show(<SIEExistingYearChoice {...base} />);
    await screen.findByText("A3 har annat innehåll");
    expect(page()).not.toContain("verifikationer läggs till som");
  });

  it("clears the plan when the replacement is picked, and asks for none", () => {
    show(<SIEExistingYearChoice {...base} mode="replace" />);
    expect(state.apiFetch).not.toHaveBeenCalled();
    expect(base.onPlan).toHaveBeenCalledWith(null);
    expect(page()).toContain(texts.sie_append.replace_hint);
  });

  it("clears the plan and says why when it cannot be read", async () => {
    state.apiFetch.mockResolvedValue(
      answer({ error: { code: "NOPE", message: "Filen finns inte" } }, 404),
    );
    const { container } = show(<SIEExistingYearChoice {...base} />);
    await waitFor(() =>
      expect(container.querySelector("p.text-destructive")).toBeTruthy(),
    );
    expect(base.onPlan).toHaveBeenLastCalledWith(null);
  });
});
