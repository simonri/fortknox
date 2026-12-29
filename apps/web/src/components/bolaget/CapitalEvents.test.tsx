// @vitest-environment jsdom
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import type { ReactNode, SelectHTMLAttributes } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { incomeYearToFile } from "@/lib/bolaget/capital/filing-year";
import sv from "@/messages/sv.json";
import { CapitalEvents, dividendBody } from "./CapitalEvents";

/** corporate.web.01 (no Accounted test renders this component): what each form sends, the preview before a booking, KU31. */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
const downloadFile = vi.hoisted(() => vi.fn());
vi.mock("@/lib/browser/download-file", () => ({ downloadFile }));
const toast = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast }),
}));
const write = vi.hoisted(() => ({ canWrite: true }));
vi.mock("@/lib/hooks/use-can-write", () => ({ useCanWrite: () => write }));
vi.mock("@/lib/reference-data/hooks", () => ({
  usePaymentBankLedger: () => "1930",
}));
// The kit's select and menus are Radix's, which jsdom cannot open: driven as a native select and as open buttons.
vi.mock("@/components/settings/SettingsRows", () => ({
  SettingsSelect: ({
    wrapperClassName: _wrapper,
    ...props
  }: SelectHTMLAttributes<HTMLSelectElement> & {
    wrapperClassName?: string;
  }) => <select {...props} />,
}));
vi.mock("@fortknox/ui/components/dropdown-menu", () => {
  const Pass = ({ children }: { children: ReactNode }) => <div>{children}</div>;
  return {
    DropdownMenu: Pass,
    DropdownMenuTrigger: Pass,
    DropdownMenuContent: Pass,
    DropdownMenuItem: ({
      children,
      onSelect,
    }: {
      children: ReactNode;
      onSelect: () => void;
    }) => (
      <button type="button" onClick={onSelect}>
        {children}
      </button>
    ),
  };
});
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
  BolagetHeader: ({ action }: { action?: ReactNode }) => (
    <header>{action}</header>
  ),
}));
vi.mock("@/lib/dates/iso", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/dates/iso")>()),
  todayIsoStockholm: () => "2026-10-30",
}));

const t = sv.bolaget_capital;
const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });
const plain = (el: Element) => (el.textContent ?? "").replace(/\s/g, " ");

const dividend = {
  dividend_id: "d1",
  decided_on: "2026-05-20",
  status: "decided",
  amount_per_share: 100,
  total_amount: 50000,
  record_date: "2026-05-20",
  payment_date: "2026-06-01",
  prudence_confirmed: true,
  holders: [
    {
      party_id: "p1",
      name: "Anna Andersson",
      identity: "19800101-****",
      share_count: 500,
      amount: 50000,
    },
  ],
};
const change = {
  capital_change_id: "c1",
  kind: "nyemission",
  decided_on: "2026-09-01",
  share_count: 100,
  share_capital_amount: 10000,
  registered_on: null,
  payment_entry_id: null,
  status: "decided",
};
const contribution = {
  shareholder_contribution_id: "s1",
  kind: "contribution",
  name: "Anna Andersson",
  promised_on: "2026-03-01",
  amount: 20000,
  conditional: true,
  status: "booked",
};
const capital = {
  dividends: [
    dividend,
    { ...dividend, dividend_id: "d2", status: "booked" },
    { ...dividend, dividend_id: "d3", status: "paid" },
  ],
  capital_changes: [change],
  contributions: [contribution],
  dividend_years: [2025, 2026],
  can_download_ku31: true,
};
const ku31 = {
  deadline: "2027-01-31",
  unbooked_dividends: 1,
  recipients: [
    {
      party_id: "p1",
      name: "Anna Andersson",
      identity: null,
      amount: 50000.5,
      reported_amount: 50000,
      reported: true,
      reason: null,
    },
    {
      party_id: "p2",
      name: "Bo Berg",
      identity: null,
      amount: 100,
      reported_amount: 100,
      reported: false,
      reason: "personnummer_missing",
    },
  ],
  famansforetag: null,
  famansforetag_derivation: { derived: true, top_four_votes_pct: 100 },
  contact: { name: "Anna", phone: null, email: null },
  blockers: [
    { code: "KU31_PERSONNUMMER_MISSING", message_sv: "x", party_id: "p2" },
    { code: "KU31_FAMANS_UNANSWERED", message_sv: "x" },
    { code: "KU31_NEW_CODE", message_sv: "Serverns mening." },
  ],
  ready: true,
};

let answers: Record<string, () => Response>;
beforeEach(() => {
  vi.clearAllMocks();
  write.canWrite = true;
  answers = {
    "GET /bolaget/capital": () => json({ data: capital }),
    "GET /bolaget/share-register": () =>
      json({
        data: {
          people: [{ party_id: "p1", name: "Anna Andersson", kind: "person" }],
        },
      }),
    "GET /bolaget/capital/ku31/2026": () => json({ data: ku31 }),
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
        <CapitalEvents />
      </IntlProvider>,
    );
  });
}
const click = async (name: string, within_ = screen.queryByRole("dialog")) => {
  const scope = within_ ? within(within_) : screen;
  await act(async () => {
    fireEvent.click(scope.getAllByRole("button", { name })[0]);
  });
};
const set = (label: string, value: string) =>
  fireEvent.change(
    within(screen.getByRole("dialog")).getByLabelText(label, { exact: true }),
    { target: { value } },
  );
const sent = (path: string, method = "POST") =>
  apiFetch.mock.calls
    .filter(([url, init]) => url === path && init?.method === method)
    .map(([, init]) => JSON.parse(init.body as string));
/** A write that previews first, then posts. */
const answerWrite = (path: string, preview: unknown = {}, rest = {}) => {
  answers[`POST ${path}?dry_run=true`] = () => json({ data: preview });
  answers[`POST ${path}`] = () => json({ data: {}, ...rest }, 201);
};

const FORM = {
  decided_on: "2026-05-20",
  decided_by: "arsstamma",
  amount_mode: "per_share",
  amount: "12,3456",
  payment_date: "",
  record_date_basis: "decision_date",
  record_date: "2026-05-25",
  prudence_confirmed: "",
  note: "  ",
};

describe("dividendBody", () => {
  it("keeps the decimals of an amount per share", () => {
    expect(dividendBody(FORM)).toEqual({
      decided_on: "2026-05-20",
      decided_by: "arsstamma",
      payment_date: null,
      record_date_basis: "decision_date",
      prudence_confirmed: false,
      amount_per_share: 12.3456,
    });
  });

  it("rounds a total to the öre, and sends another record date and a note", () => {
    expect(
      dividendBody({
        ...FORM,
        amount_mode: "total",
        amount: "50 000,005",
        payment_date: "2026-06-01",
        record_date_basis: "other",
        prudence_confirmed: "true",
        note: " Enligt stämman ",
      }),
    ).toEqual({
      decided_on: "2026-05-20",
      decided_by: "arsstamma",
      payment_date: "2026-06-01",
      record_date_basis: "other",
      record_date: "2026-05-25",
      prudence_confirmed: true,
      total_amount: 50000.01,
      note: "Enligt stämman",
    });
  });
});

describe("incomeYearToFile", () => {
  it("is last year in January and this year from February", () => {
    expect(incomeYearToFile("2027-01-31")).toBe(2026);
    expect(incomeYearToFile("2027-02-01")).toBe(2027);
  });
});

describe("CapitalEvents", () => {
  it("previews a dividend per holder before it is saved, and passes on the warnings", async () => {
    answerWrite(
      "/bolaget/capital/dividends",
      {
        total_amount: 50000,
        holders: dividend.holders,
        warnings: ["Fritt eget kapital räcker inte."],
      },
      { warnings: [{ message_sv: "Obs.", message_en: "Note." }] },
    );
    await show();
    await click(t.new_dividend);
    set(t.field_amount, "100");
    await click(t.preview_action);
    const dialog = screen.getByRole("dialog");
    expect(plain(dialog)).toContain("Anna Andersson");
    expect(plain(dialog)).toContain("Fritt eget kapital räcker inte.");
    expect(sent("/bolaget/capital/dividends")).toHaveLength(0);
    await click(t.dividend_confirm);
    expect(sent("/bolaget/capital/dividends")).toEqual([
      {
        decided_on: "2026-10-30",
        decided_by: "arsstamma",
        payment_date: null,
        record_date_basis: "decision_date",
        prudence_confirmed: false,
        amount_per_share: 100,
      },
    ]);
    expect(toast).toHaveBeenCalledWith({
      title: t.dividend_saved,
      description: "Obs.",
    });
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("books a decided dividend, showing the verifikat's lines first", async () => {
    answerWrite("/bolaget/capital/dividends/d1/book", {
      lines: [
        { account_number: "2091", debit: 50000, credit: 0 },
        { account_number: "2898", debit: 0, credit: 50000 },
      ],
    });
    await show();
    await click(t.book_action);
    await click(t.preview_action);
    expect(within(screen.getByRole("dialog")).getByText("2898")).toBeTruthy();
    await click(t.book_confirm);
    expect(sent("/bolaget/capital/dividends/d1/book")).toEqual([
      { prudence_confirmed: true },
    ]);
    expect(toast).toHaveBeenCalledWith({ title: t.book_saved });
  });

  it("pays a booked dividend on its payment day, and says why a refused one failed", async () => {
    await show();
    await click(t.pay_action);
    answers["POST /bolaget/capital/dividends/d2/pay?dry_run=true"] = () =>
      json({ error: { code: "X", message: "Nekat", message_en: "No" } }, 400);
    await click(t.preview_action);
    expect(sent("/bolaget/capital/dividends/d2/pay?dry_run=true")).toEqual([
      { paid_on: "2026-06-01", bank_account: "1930" },
    ]);
    expect(toast).toHaveBeenCalledWith(
      expect.objectContaining({ title: t.pay_failed, variant: "destructive" }),
    );
    expect(
      within(screen.getByRole("dialog")).getByRole("button", {
        name: t.preview_action,
      }),
    ).toBeTruthy();
  });

  it("cancels a decided dividend", async () => {
    answers["POST /bolaget/capital/dividends/d1/cancel"] = () =>
      json({ data: {} });
    await show();
    await click(t.cancel_action);
    expect(sent("/bolaget/capital/dividends/d1/cancel")).toEqual([{}]);
    expect(toast).toHaveBeenCalledWith({ title: t.cancel_saved });
  });

  it("opens the split of a dividend per holder", async () => {
    await show();
    fireEvent.click(screen.getAllByRole("button", { name: /2026/ })[0]);
    const dialog = screen.getByRole("dialog");
    expect(plain(dialog)).toContain("Anna Andersson");
    expect(plain(dialog)).toContain("500");
  });

  it("books a contribution from a new holder, and the repayment of a conditional one", async () => {
    answerWrite("/bolaget/capital/contributions");
    await show();
    await click(t.new_contribution);
    set(t.party_name, " Cecilia ");
    set(t.field_amount, "20 000");
    fireEvent.click(screen.getByLabelText(t.field_conditional));
    await click(t.preview_action);
    await click(t.contribution_confirm);
    await click(t.new_contribution);
    set(t.field_contribution_kind, "repayment");
    set(t.field_repays, "s1");
    set(t.field_repayment_decided_on, "2026-10-01");
    set(t.field_amount, "5000");
    await click(t.preview_action);
    await click(t.contribution_confirm);
    expect(sent("/bolaget/capital/contributions")).toEqual([
      {
        kind: "contribution",
        party_id: null,
        holder_name: "Cecilia",
        holder_kind: "person",
        conditional: true,
        promised_on: "2026-10-30",
        amount: 20000,
        counter_account: "1930",
      },
      {
        kind: "repayment",
        repays_contribution_id: "s1",
        decided_on: "2026-10-01",
        decided_by: "arsstamma",
        promised_on: "2026-10-30",
        amount: 5000,
        counter_account: "1930",
      },
    ]);
  });

  it("sends only the fields of the chosen capital change", async () => {
    answerWrite("/bolaget/capital/changes");
    await show();
    const record = async () => {
      await click(t.preview_action);
      await click(t.change_confirm);
    };
    await click(t.new_change);
    set(t.field_share_count, "1 000");
    set(t.field_price_per_share, "12,5");
    set(t.field_subscriber, "p1");
    set(t.field_allot_count, "400");
    await record();
    await click(t.new_change);
    set(t.field_change_kind, "fondemission");
    set(t.field_share_capital_amount, "25000");
    set(t.field_source_account, "2086");
    await record();
    await click(t.new_change);
    set(t.field_change_kind, "minskning");
    set(t.field_purpose, "fri_fond");
    await record();
    const base = { decided_on: "2026-10-30", decided_by: "extra_stamma" };
    expect(sent("/bolaget/capital/changes")).toEqual([
      {
        ...base,
        kind: "nyemission",
        share_count: 1000,
        price_per_share: 12.5,
        allotments: [{ party_id: "p1", share_count: 400 }],
      },
      {
        ...base,
        kind: "fondemission",
        share_count: 0,
        share_capital_amount: 25000,
        source_account: "2086",
      },
      { ...base, kind: "minskning", share_count: 0, purpose: "fri_fond" },
    ]);
  });

  it("books a nyemission's payment before its registration", async () => {
    answerWrite("/bolaget/capital/changes/c1/book");
    await show();
    expect(
      screen.queryByRole("button", { name: t.change_register_action }),
    ).toBeNull();
    await click(t.change_pay_action);
    await click(t.preview_action);
    answers["GET /bolaget/capital"] = () =>
      json({
        data: {
          ...capital,
          capital_changes: [{ ...change, payment_entry_id: "e1" }],
        },
      });
    await click(t.book_confirm);
    await screen.findByRole("button", { name: t.change_register_action });
    expect(
      screen.queryByRole("button", { name: t.change_pay_action }),
    ).toBeNull();
    await click(t.change_register_action);
    await click(t.preview_action);
    await click(t.book_confirm);
    expect(sent("/bolaget/capital/changes/c1/book")).toEqual([
      { step: "payment", date: "2026-10-30", bank_account: "1930" },
      { step: "registration", date: "2026-10-30", bank_account: null },
    ]);
  });

  it("records who received a dividend already in the ledger", async () => {
    answers["GET /bolaget/capital/dividends/ledger?year=2026"] = () =>
      json({
        data: {
          payouts: [
            {
              journal_entry_id: "e9",
              voucher: "A12",
              entry_date: "2026-04-15",
              amount: 30000,
            },
          ],
        },
      });
    answerWrite("/bolaget/capital/dividends/ledger");
    await show();
    await click(t.ledger_action);
    set(t.field_payout, "e9");
    set(t.field_recipient, "p1");
    set(t.field_amount, "10000");
    await click(t.ledger_add_recipient);
    const dialog = within(screen.getByRole("dialog"));
    fireEvent.change(dialog.getByLabelText(t.party_name), {
      target: { value: "Bo" },
    });
    fireEvent.change(dialog.getAllByLabelText(t.field_amount)[1], {
      target: { value: "20000" },
    });
    await click(t.preview_action);
    await click(t.ledger_confirm);
    expect(sent("/bolaget/capital/dividends/ledger")).toEqual([
      {
        decided_on: "2026-04-15",
        decided_by: "arsstamma",
        paid_on: "2026-04-15",
        payout_entry_id: "e9",
        recipients: [
          { party_id: "p1", amount: 10000 },
          { name: "Bo", kind: "person", amount: 20000 },
        ],
      },
    ]);
  });

  it("says what stops KU31, the server's sentence for an unknown reason, and saves the answers", async () => {
    answers["PUT /bolaget/capital/ku31/2026"] = () =>
      json({ data: { ...ku31, famansforetag: true, blockers: [] } });
    await show();
    const page = plain(document.body);
    expect(page).toContain(
      t.blocker_personnummer_missing.replace("{name}", "Bo Berg"),
    );
    expect(page).toContain(t.blocker_famans_unanswered);
    expect(page).toContain("Serverns mening.");
    fireEvent.change(screen.getByLabelText(t.ku31_famans_question), {
      target: { value: "true" },
    });
    fireEvent.change(screen.getByLabelText(t.ku31_contact_phone), {
      target: { value: "08-1" },
    });
    await click(t.ku31_save);
    expect(sent("/bolaget/capital/ku31/2026", "PUT")).toEqual([
      {
        famansforetag: true,
        contact_name: "Anna",
        contact_phone: "08-1",
        contact_email: "",
      },
    ]);
    expect(toast).toHaveBeenCalledWith({ title: t.ku31_saved });
    expect(plain(document.body)).not.toContain("Serverns mening.");
  });

  it("downloads the KU31 file under the server's name, and says when it could not", async () => {
    downloadFile.mockResolvedValue({ ok: false, reason: "timeout" });
    await show();
    await click(t.ku31_download);
    expect(downloadFile).toHaveBeenCalledWith(
      expect.objectContaining({
        url: expect.stringMatching(/\/bolaget\/capital\/ku31\/2026\/file$/),
        preferServerFilename: true,
      }),
    );
    expect(toast).toHaveBeenCalledWith({
      title: sv.common.download_timeout,
      variant: "destructive",
    });
  });

  it("never shows one year's KU31 for another that could not be read", async () => {
    answers["GET /bolaget/capital/ku31/2025"] = () => json({}, 500);
    await show();
    expect(screen.getByText(t.ku31_personnummer_missing)).toBeTruthy();
    await act(async () => {
      fireEvent.change(screen.getByLabelText(t.ku31_year), {
        target: { value: "2025" },
      });
    });
    await waitFor(() =>
      expect(screen.queryByText(t.ku31_personnummer_missing)).toBeNull(),
    );
    expect(screen.getByRole("button", { name: sv.common.retry })).toBeTruthy();
  });

  it("offers nothing to write to a reader, nor the file to anyone but an administrator", async () => {
    write.canWrite = false;
    answers["GET /bolaget/capital"] = () =>
      json({ data: { ...capital, can_download_ku31: false } });
    await show();
    for (const name of [
      t.new_dividend,
      t.book_action,
      t.pay_action,
      t.change_pay_action,
      t.ku31_save,
    ])
      expect(screen.queryByRole("button", { name })).toBeNull();
    expect(
      screen
        .getByRole("button", { name: t.ku31_download })
        .hasAttribute("disabled"),
    ).toBe(true);
    expect(screen.getByText(t.ku31_admin_only)).toBeTruthy();
  });

  it("says that the page could not be read, and reads again on retry", async () => {
    const good = answers["GET /bolaget/capital"];
    answers["GET /bolaget/capital"] = () => json({}, 500);
    await show();
    expect(await screen.findByText(t.load_failed)).toBeTruthy();
    answers["GET /bolaget/capital"] = good;
    await click(sv.common.retry);
    expect(await screen.findByText(t.dividends_heading)).toBeTruthy();
  });
});
