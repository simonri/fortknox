// @vitest-environment jsdom
import { readFileSync } from "node:fs";
import path from "node:path";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import type { ReactNode, SelectHTMLAttributes } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ownerTaxOpeningYear } from "@/lib/bolaget/capital/filing-year";
import { supportedK10Years } from "@/lib/bolaget/owner-tax/k10-parameters";
import sv from "@/messages/sv.json";
import { loanBody, OwnerTax } from "./OwnerTax";

/** corporate.web.02 (no Accounted test renders this component): what each form sends, the preview before a save, the K10, loan and KU20 sections, the files. */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
const downloadFile = vi.hoisted(() => vi.fn());
vi.mock("@/lib/browser/download-file", () => ({
  downloadFile,
  RENDERED_DOWNLOAD_TIMEOUT_MS: 60_000,
}));
const toast = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast }),
}));
const write = vi.hoisted(() => ({ canWrite: true }));
vi.mock("@/lib/hooks/use-can-write", () => ({ useCanWrite: () => write }));
// The kit's select is Radix's, which jsdom cannot open: driven as a native select.
vi.mock("@/components/settings/SettingsRows", () => ({
  SettingsSelect: ({
    wrapperClassName: _wrapper,
    ...props
  }: SelectHTMLAttributes<HTMLSelectElement> & {
    wrapperClassName?: string;
  }) => <select {...props} />,
}));
vi.mock("@/components/common/ContextPicker", () => ({
  ContextPicker: ({
    ariaLabel,
    items,
    value,
    onChange,
  }: {
    ariaLabel: string;
    items: Array<{ id: string; label: string }>;
    value: string;
    onChange: (id: string) => void;
  }) => (
    <select
      aria-label={ariaLabel}
      value={value}
      onChange={(e) => onChange(e.target.value)}
    >
      {items.map((i) => (
        <option key={i.id} value={i.id}>
          {i.label}
        </option>
      ))}
    </select>
  ),
}));
vi.mock("@/components/bolaget/BolagetHeader", () => ({
  BolagetHeader: ({
    action,
    toolbar,
  }: {
    action?: ReactNode;
    toolbar?: ReactNode;
  }) => (
    <header>
      {toolbar}
      {action}
    </header>
  ),
}));
vi.mock("@/lib/dates/iso", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/dates/iso")>()),
  todayIsoStockholm: () => "2026-10-30",
}));

const t = sv.bolaget_owner_tax;
const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });
const plain = (el: Element) => (el.textContent ?? "").replace(/\s/g, " ");

const owner = {
  party_id: "p1",
  name: "Anna Andersson",
  shares_at_start: 1500,
  inputs: {
    saved_dividend_space: 0,
    cost_basis_override: 25000.5,
    payroll_base_override: null,
    own_pay_override: null,
    uses_basic_amount: true,
    note: null,
  },
  result: {
    lines: [
      {
        key: "ownership_share",
        label_sv: "Ägarandel",
        amount: 62.5,
        unit: "percent",
        detail_sv: "Aktieboken",
      },
      {
        key: "basic_amount",
        label_sv: "Grundbelopp",
        amount: 322400,
        unit: "sek",
        detail_sv: "4 inkomstbasbelopp",
      },
    ],
    total_limit: 322400,
    dividend: 50000,
    saved_space_carried_forward: 272400,
  },
  warnings: [{ code: "W", message_sv: "Kontrollera omkostnadsbeloppet." }],
};
const loan = {
  owner_loan_id: "l1",
  party: { party_id: "p1", name: "Anna Andersson" },
  kind: "loan",
  direction: "lends",
  relation: "none",
  account: "1685",
  principal: 10000,
  outstanding: 8000,
  interest_rate: 4.5,
  start_date: "2026-02-01",
  terms: null,
  exception: "none",
  exception_note: "Anteckning",
  status: "active",
  repaid_on: null,
  loan_ban: { status: "prohibited", special_list: false },
  interest: [{ income_year: 2026, interest_amount: 360, tax_withheld: 108 }],
};
const recipient = {
  party_id: "p1",
  name: "Anna Andersson",
  identity: "19800101-****",
  tax_withheld: 100,
  reported_interest: 360,
  reported_tax: 100,
  delagare: true,
  expected_tax: 108,
};
const makePage = () => ({
  year: 2026,
  k10: {
    income_year: 2026,
    supported: true,
    supported_years: [2026],
    unsupported_reason_sv: null as string | null,
    famansforetag: { value: true, confirmed: false },
    payroll: { year: 2025, total: 480000, runs: 12 },
    owners: [owner],
    company_holders: [{ party_id: "c1", name: "Holding AB", shares: 100 }],
  },
  loans: {
    as_of: "2026-10-30",
    flagged: 1,
    loans: [
      loan,
      {
        ...loan,
        owner_loan_id: "l2",
        party: { party_id: "p2", name: "Bo Berg" },
        kind: "security",
        account: null,
        principal: 70000,
        outstanding: 0,
        loan_ban: { status: "exception", special_list: true },
      },
      {
        ...loan,
        owner_loan_id: "l3",
        party: { party_id: "p3", name: "Cecilia Carlsson" },
        direction: "borrows",
        account: "2893",
        status: "cancelled",
        loan_ban: { status: "prohibited", special_list: false },
      },
    ],
    reconciliation: [
      {
        account: "1685",
        register_amount: 8000,
        ledger_amount: 9500,
        difference: 1500,
        matches: false,
      },
      {
        account: "2893",
        register_amount: 0,
        ledger_amount: null,
        difference: null,
        matches: null,
      },
    ],
  },
  special_list: [{ owner_loan_id: "l2" }],
  ku20: {
    income_year: 2026,
    recipients: [recipient],
    blockers: [] as Array<{ code: string; message_sv: string }>,
    warnings: [{ code: "KU20_TAX", message_sv: "Skatteavdraget avviker." }],
    ready: true,
  },
  board_note: {
    balance_date: "2026-12-31",
    applicable: false,
    heading_sv: "Lån till ledande befattningshavare",
    text_sv: null as string | null,
  },
  can_download_ku20: true,
});

let data: ReturnType<typeof makePage>;
let answers: Record<string, () => Response>;
beforeEach(() => {
  vi.clearAllMocks();
  write.canWrite = true;
  data = makePage();
  downloadFile.mockResolvedValue({ ok: true, filename: "x" });
  answers = {
    "GET /bolaget/owner-tax?year=2026": () => json({ data }),
    "GET /bolaget/share-register": () =>
      json({
        data: {
          people: [
            { party_id: "p1", name: "Anna Andersson", kind: "person" },
            { party_id: "p2", name: "Bo Berg", kind: "person" },
          ],
        },
      }),
  };
  apiFetch.mockImplementation(async (url: string, init?: RequestInit) => {
    const answer = answers[`${init?.method ?? "GET"} ${url}`];
    if (!answer) throw new Error(`unexpected ${init?.method ?? "GET"} ${url}`);
    return answer();
  });
});
afterEach(cleanup);

async function show() {
  await act(async () => {
    render(
      <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
        <OwnerTax />
      </IntlProvider>,
    );
  });
}
const click = async (name: string, scope_?: HTMLElement) => {
  const within_ = scope_ ?? screen.queryByRole("dialog");
  const scope = within_ ? within(within_) : screen;
  await act(async () => {
    fireEvent.click(scope.getAllByRole("button", { name })[0]);
  });
};
const field = (label: string) =>
  within(screen.getByRole("dialog")).getByLabelText<HTMLInputElement>(label, {
    exact: true,
  });
const set = (label: string, value: string) =>
  fireEvent.change(field(label), { target: { value } });
const sent = (url: string, method = "POST") =>
  apiFetch.mock.calls
    .filter(([u, init]) => u === url && init?.method === method)
    .map(([, init]) => JSON.parse(init.body as string));
const answerWrite = (method: string, url: string, preview: unknown = {}) => {
  answers[`${method} ${url}?dry_run=true`] = () => json({ data: preview });
  answers[`${method} ${url}`] = () => json({ data: {} });
};
const row = (text: string) =>
  screen
    .getAllByText(text)
    .map((el) => el.closest("tr"))
    .find((tr) => tr !== null) as HTMLElement;
const pageLoads = () =>
  apiFetch.mock.calls.filter(([u]) => u === "/bolaget/owner-tax?year=2026")
    .length;

const FORM = {
  party: "p1",
  name: "",
  party_kind: "person",
  org_number: "",
  direction: "borrows",
  kind: "loan",
  relation: "none",
  related_to: "p2",
  relation_detail: "",
  account: "2893",
  principal: "120 000,005",
  interest_rate: "",
  start_date: "2026-10-30",
  maturity_date: "",
  terms: " ",
  exception: "none",
  exception_note: "",
};

describe("loanBody", () => {
  it("names a known party and leaves out what is empty", () => {
    expect(loanBody(FORM)).toEqual({
      direction: "borrows",
      kind: "loan",
      relation: "none",
      principal: 120000.01,
      start_date: "2026-10-30",
      party_id: "p1",
      account: "2893",
    });
  });

  it("sends a new company, who it is related through, the terms and the exception", () => {
    expect(
      loanBody({
        ...FORM,
        party: "__new",
        name: " Bolaget AB ",
        party_kind: "company",
        org_number: " 556000-0000 ",
        direction: "lends",
        kind: "security",
        relation: "controlled_entity",
        relation_detail: " Dotterbolag ",
        interest_rate: "4,125",
        maturity_date: "2028-01-01",
        terms: " Amortering ",
        exception: "business_loan",
        exception_note: " Rörelselån ",
      }),
    ).toEqual({
      direction: "lends",
      kind: "security",
      relation: "controlled_entity",
      principal: 120000.01,
      start_date: "2026-10-30",
      party_name: "Bolaget AB",
      party_kind: "company",
      party_org_number: "556000-0000",
      related_to_party_id: "p2",
      relation_detail: "Dotterbolag",
      interest_rate: 4.125,
      maturity_date: "2028-01-01",
      terms: "Amortering",
      exception: "business_loan",
      exception_note: "Rörelselån",
    });
  });

  it("leaves out a person's organisation number, and an unchosen insider is null", () => {
    const body = loanBody({
      ...FORM,
      party: "__new",
      name: "Bo",
      org_number: "556000-0000",
      relation: "related_person",
      related_to: "",
    });
    expect(body).not.toHaveProperty("party_org_number");
    expect(body.related_to_party_id).toBeNull();
  });
});

describe("the year the page opens on", () => {
  it("is the year to file, or the latest earlier year with K10 figures", () => {
    expect(ownerTaxOpeningYear("2026-06-01")).toBe(2026);
    expect(ownerTaxOpeningYear("2027-01-15")).toBe(2026);
    expect(ownerTaxOpeningYear("2029-05-02")).toBe(2026);
    expect(ownerTaxOpeningYear("2026-01-20")).toBe(2025);
  });

  it("knows the same K10 years as the API", () => {
    const source = readFileSync(
      path.resolve(
        __dirname,
        "../../../../../services/api/src/api/corporate/owner_tax/k10_parameters.py",
      ),
      "utf8",
    );
    const years = [...source.matchAll(/^ +(\d{4}): K10Parameters\(/gm)].map(
      (m) => Number(m[1]),
    );
    expect(supportedK10Years()).toEqual(years);
  });
});

describe("OwnerTax", () => {
  it("shows each owner's K10 figures and opens the lines with their source", async () => {
    await show();
    const text = plain(document.body);
    expect(text).toContain("K10-underlag 2026");
    expect(text).toContain(`${t.famans_yes} ${t.famans_derived}`);
    expect(text).toContain(
      "Bolag som äger aktier lämnar ingen K10: Holding AB.",
    );
    const cells = plain(row("Anna Andersson"));
    expect(cells).toContain("1 500");
    expect(cells).toContain("322 400");
    expect(cells).toContain("272 400");
    expect(cells).toContain(t.check_badge);
    await click("Anna Andersson");
    const dialog = plain(screen.getByRole("dialog"));
    expect(dialog).toContain("K10-underlag 2026: Anna Andersson");
    expect(dialog).toContain("Kontrollera omkostnadsbeloppet.");
    expect(dialog).toContain("62,5 %");
    expect(dialog).toContain("4 inkomstbasbelopp");
  });

  it("previews an owner's own figures, then saves them and reads the page again", async () => {
    const url = "/bolaget/owner-tax/k10/2026/owners/p1";
    answerWrite("PUT", url);
    await show();
    await click(t.edit_inputs);
    expect(field(t.field_saved_dividend_space).value).toBe("");
    expect(field(t.field_cost_basis_override).value).toBe("25000.5");
    set(t.field_saved_dividend_space, "12 500,50");
    set(t.field_cost_basis_override, "");
    set(t.field_own_pay_override, "300000");
    await click(t.preview_action);
    expect(plain(screen.getByRole("dialog"))).toContain(t.inputs_preview);
    expect(sent(url, "PUT")).toHaveLength(0);
    // A change asks for a new preview.
    fireEvent.click(field(t.field_uses_basic_amount));
    expect(
      within(screen.getByRole("dialog")).queryByRole("button", {
        name: t.save,
      }),
    ).toBeNull();
    await click(t.preview_action);
    await click(t.save);
    expect(sent(url, "PUT")).toEqual([
      {
        uses_basic_amount: false,
        note: null,
        saved_dividend_space: 12500.5,
        cost_basis_override: null,
        payroll_base_override: null,
        own_pay_override: 300000,
      },
    ]);
    expect(toast).toHaveBeenCalledWith({ title: t.inputs_saved });
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(pageLoads()).toBe(2);
  });

  it("sends an empty sparat utdelningsutrymme as 0", async () => {
    const url = "/bolaget/owner-tax/k10/2026/owners/p1";
    answerWrite("PUT", url);
    await show();
    await click(t.edit_inputs);
    await click(t.preview_action);
    await click(t.save);
    expect(sent(url, "PUT")).toEqual([
      expect.objectContaining({
        saved_dividend_space: 0,
        cost_basis_override: 25000.5,
        uses_basic_amount: true,
      }),
    ]);
  });

  it("refuses an amount it cannot read, without asking the API", async () => {
    await show();
    await click(t.edit_inputs);
    set(t.field_payroll_base_override, "abc");
    await click(t.preview_action);
    expect(toast).toHaveBeenCalledWith({
      title: t.save_failed,
      description: t.amount_invalid,
      variant: "destructive",
    });
    expect(
      sent("/bolaget/owner-tax/k10/2026/owners/p1?dry_run=true", "PUT"),
    ).toHaveLength(0);
  });

  it("shows the låneförbud check of a loan to an owner before it is saved", async () => {
    answerWrite("POST", "/bolaget/owner-tax/loans", {
      loan_ban: { status: "prohibited" },
      warnings: ["Lånet är förbjudet.", 3],
    });
    await show();
    await click(t.new_loan);
    expect(screen.queryByLabelText(t.field_exception)).toBeNull();
    expect(field(t.field_account).value).toBe("2893");
    set(t.field_direction, "lends");
    expect(field(t.field_account).value).toBe("1685");
    set(t.field_principal, "10 000");
    set(t.field_exception, "business_loan");
    set(t.field_relation, "related_person");
    set(t.field_related_to, "p2");
    await click(t.preview_action);
    const dialog = plain(screen.getByRole("dialog"));
    expect(dialog).toContain(t.ban_prohibited);
    expect(dialog).toContain("Lånet är förbjudet.");
    expect(dialog).not.toContain(t.preview_ok);
    expect(sent("/bolaget/owner-tax/loans")).toHaveLength(0);
    await click(t.save);
    expect(sent("/bolaget/owner-tax/loans")).toEqual([
      {
        direction: "lends",
        kind: "loan",
        relation: "related_person",
        principal: 10000,
        start_date: "2026-10-30",
        party_id: "p1",
        related_to_party_id: "p2",
        account: "1685",
        exception: "business_loan",
      },
    ]);
    expect(toast).toHaveBeenCalledWith({ title: t.loan_saved });
  });

  it("registers security for a new company, which has no account", async () => {
    answerWrite("POST", "/bolaget/owner-tax/loans");
    await show();
    await click(t.new_loan_lends);
    set(t.field_counterparty, "__new");
    set(t.field_name, "Bolaget AB");
    set(t.field_party_kind, "company");
    set(t.field_org_number, "556000-0000");
    set(t.field_kind, "security");
    expect(screen.queryByLabelText(t.field_account)).toBeNull();
    set(t.field_principal, "5000");
    await click(t.preview_action);
    expect(plain(screen.getByRole("dialog"))).toContain(t.preview_ok);
    await click(t.save);
    expect(sent("/bolaget/owner-tax/loans")).toEqual([
      expect.objectContaining({
        kind: "security",
        party_name: "Bolaget AB",
        party_org_number: "556000-0000",
      }),
    ]);
    expect(sent("/bolaget/owner-tax/loans")[0]).not.toHaveProperty("account");
  });

  it("keeps the form open and says why when a preview is refused", async () => {
    answers["POST /bolaget/owner-tax/loans?dry_run=true"] = () =>
      json({ error: { code: "X", message: "Nekat" } }, 400);
    await show();
    await click(t.new_loan);
    set(t.field_principal, "1");
    await click(t.preview_action);
    expect(toast).toHaveBeenCalledWith(
      expect.objectContaining({ title: t.save_failed, variant: "destructive" }),
    );
    expect(
      within(screen.getByRole("dialog")).getByRole("button", {
        name: t.preview_action,
      }),
    ).toBeTruthy();
  });

  it("lists the loans with their check, and what the ledger says", async () => {
    await show();
    const loans = within(
      screen.getByText(t.loans_heading).closest("section") as HTMLElement,
    );
    const cells = (name: string) =>
      plain(loans.getByText(name).closest("tr") as HTMLElement);
    expect(cells("Anna Andersson")).toContain(t.ban_prohibited_chip);
    expect(cells("Anna Andersson")).toContain("4,5 %");
    expect(cells("Bo Berg")).toContain(t.kind_security);
    expect(cells("Bo Berg")).toContain("70 000");
    expect(cells("Bo Berg")).toContain(t.special_list_chip);
    expect(cells("Bo Berg")).not.toContain(t.interest_action);
    expect(cells("Cecilia Carlsson")).toContain(t.status_cancelled);
    expect(cells("Cecilia Carlsson")).not.toContain(t.edit_action);
    const text = plain(document.body);
    expect(text).toContain("1 lån omfattas av låneförbudet utan undantag");
    expect(text).toContain("Särskild förteckning 2026 (21 kap. 10 §): 1 lån.");
    expect(text).toContain("1 500");
    expect(text).toContain(t.ledger_unread);
  });

  it("marks a loan repaid, with the day", async () => {
    answerWrite("PATCH", "/bolaget/owner-tax/loans/l1");
    await show();
    await click(t.edit_action);
    set(t.field_interest_rate, "");
    set(t.field_status, "repaid");
    set(t.field_repaid_on, "2026-10-01");
    await click(t.preview_action);
    await click(t.save);
    expect(sent("/bolaget/owner-tax/loans/l1", "PATCH")).toEqual([
      {
        outstanding: 8000,
        interest_rate: null,
        terms: null,
        exception: "none",
        exception_note: "Anteckning",
        status: "repaid",
        repaid_on: "2026-10-01",
      },
    ]);
  });

  it("saves the year's interest, starting from what is registered", async () => {
    const url = "/bolaget/owner-tax/loans/l1/interest";
    answerWrite("POST", url);
    await show();
    await click(t.interest_action);
    expect(field(t.field_interest_amount).value).toBe("360");
    expect(field(t.field_tax_withheld).value).toBe("108");
    set(t.field_interest_amount, "400,50");
    set(t.field_tax_withheld, "");
    await click(t.preview_action);
    await click(t.save);
    expect(sent(url)).toEqual([
      { income_year: 2026, interest_amount: 400.5, tax_withheld: 0 },
    ]);
    expect(toast).toHaveBeenCalledWith({ title: t.interest_saved });
  });

  it("fetches the PDFs and the KU20 file on the click, and says why one failed", async () => {
    await show();
    const [k10Pdf, listPdf, ku20File] = [
      t.pdf,
      t.special_list_pdf,
      t.ku20_download,
    ].map((name) => screen.getByRole("link", { name }));
    fireEvent.click(k10Pdf);
    fireEvent.click(listPdf);
    expect(
      downloadFile.mock.calls.map(([o]) => new URL(o.url, "http://x").pathname),
    ).toEqual([
      expect.stringMatching(
        /\/bolaget\/owner-tax\/k10\/2026\/owners\/p1\/pdf$/,
      ),
      expect.stringMatching(/\/bolaget\/owner-tax\/special-list\/2026$/),
    ]);
    downloadFile.mockResolvedValue({
      ok: false,
      reason: "server",
      status: 400,
      message: "Nekat",
      body: null,
    });
    await act(async () => {
      fireEvent.click(ku20File);
    });
    expect(downloadFile).toHaveBeenLastCalledWith(
      expect.objectContaining({
        url: expect.stringMatching(/\/bolaget\/owner-tax\/ku20\/2026\/file$/),
        preferServerFilename: true,
      }),
    );
    expect(toast).toHaveBeenCalledWith({
      title: "Nekat",
      variant: "destructive",
    });
  });

  it("shows the KU20 recipients, and no file while something blocks it", async () => {
    data.ku20.blockers = [{ code: "B", message_sv: "Kontaktperson saknas." }];
    data.ku20.ready = false;
    await show();
    const section = screen.getByText("KU20 2026").closest("section");
    const text = plain(section as HTMLElement);
    expect(text).toContain("19800101-****");
    expect(text).toContain("Kontaktperson saknas.");
    expect(text).toContain("Skatteavdraget avviker.");
    expect(screen.queryByRole("link", { name: t.ku20_download })).toBeNull();
  });

  it("keeps the KU20 file from those who may not download it", async () => {
    data.can_download_ku20 = false;
    await show();
    expect(screen.queryByRole("link", { name: t.ku20_download })).toBeNull();
  });

  it("says why a year has no underlag, and shows the board note's text", async () => {
    data.k10.supported = false;
    data.k10.unsupported_reason_sv = "Reglerna gäller från 2026.";
    data.board_note.applicable = true;
    data.board_note.text_sv = "Lån till styrelsen 8 000 kr.";
    await show();
    const text = plain(document.body);
    expect(text).toContain(t.k10_unsupported_title);
    expect(text).toContain("Reglerna gäller från 2026.");
    expect(text).toContain("Lån till styrelsen 8 000 kr.");
    expect(text).not.toContain(t.note_none);
  });

  it("offers no writes to a reader", async () => {
    write.canWrite = false;
    await show();
    for (const name of [
      t.new_loan,
      t.new_loan_lends,
      t.edit_inputs,
      t.edit_action,
      t.interest_action,
    ])
      expect(screen.queryByRole("button", { name })).toBeNull();
    expect(screen.getByRole("link", { name: t.pdf })).toBeTruthy();
  });

  it("never lets another year's figures stand in for one that could not be read", async () => {
    await show();
    answers["GET /bolaget/owner-tax?year=2025"] = () => json({}, 500);
    await act(async () => {
      fireEvent.change(screen.getByLabelText(t.year), {
        target: { value: "2025" },
      });
    });
    expect(screen.getByText(t.load_failed)).toBeTruthy();
    expect(screen.queryByText("K10-underlag 2026")).toBeNull();
    answers["GET /bolaget/owner-tax?year=2025"] = () =>
      json({ data: { ...data, k10: { ...data.k10, income_year: 2025 } } });
    await click(sv.common.retry);
    expect(screen.getByText("K10-underlag 2025")).toBeTruthy();
  });

  it("keeps the page with one line above it when a refresh fails", async () => {
    answerWrite("PATCH", "/bolaget/owner-tax/loans/l1");
    await show();
    await click(t.edit_action);
    await click(t.preview_action);
    answers["GET /bolaget/owner-tax?year=2026"] = () => json({}, 500);
    await click(t.save);
    expect(plain(document.body)).toContain(sv.common.refresh_failed);
    expect(screen.getByText("K10-underlag 2026")).toBeTruthy();
  });
});
