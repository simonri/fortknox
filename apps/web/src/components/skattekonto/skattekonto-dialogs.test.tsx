// @vitest-environment jsdom
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import type { ComponentProps, ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import SkattekontoBookDialog from "@/components/skattekonto/SkattekontoBookDialog";
import { SkattekontoMatchDialog } from "@/components/skattekonto/SkattekontoMatchDialog";
import { Toaster } from "@/components/ui/toaster";
import { takeSkvManualPrefill } from "@/lib/skatteverket/manual-verifikat-prefill";
import sv from "@/messages/sv.json";
import type {
  SkattekontoTransactionWithSuggestion,
  StoredSkattekontoTransaction,
} from "@/types/skatteverket";

/**
 * tax.web.01 (no Accounted test of either dialog): what each suggestion state offers, the requests a booking and a
 * link send, and the answers a refusal turns the dialog into. The routes are the skatteverket module's.
 */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
const push = vi.hoisted(() => vi.fn());
vi.mock("@/lib/navigation/app-router", () => ({
  useAppRouter: () => ({ push }),
}));
vi.mock("@/components/settings/useSettings", () => ({
  useCompanySettings: () => ({
    settings: { default_voucher_series_per_source_type: { tax_account: "S" } },
  }),
}));
vi.mock("@/components/auth/HrefLink", () => ({
  Link: ({ children, ...props }: { href: string; children: ReactNode }) => (
    <a {...props}>{children}</a>
  ),
}));
vi.mock("@/components/skattekonto/SkattekontoLinkProposalsDialog", () => ({
  SkattekontoLinkProposalsDialog: ({ focusRowId }: { focusRowId: string }) => (
    <div data-testid="proposals">{focusRowId}</div>
  ),
}));

const ID = "4f9c2b1a-0d3e-4c5b-8a7f-1e2d3c4b5a69";
const TX = "/extensions/ext/skatteverket/skattekonto/transaktioner";
const PROBE = `GET ${TX}/${ID}/match-candidates`;
const BATCH = `POST ${TX}/bokfor-batch`;
const DRAFT = `POST ${TX}/${ID}/bokfor`;
const LINK = `POST ${TX}/${ID}/match`;

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });
let answers: Record<string, () => Response | Promise<Response>>;
const sent = (key: string) =>
  apiFetch.mock.calls
    .filter(([path, init]) => `${init?.method ?? "GET"} ${path}` === key)
    .map(([, init]) => (init?.body ? JSON.parse(init.body) : undefined));

const row = (values: Partial<SkattekontoTransactionWithSuggestion> = {}) =>
  ({
    id: ID,
    transaktionsdatum: "2026-11-12",
    transaktionstext: "Debiterad preliminärskatt",
    belopp_skatteverket: -2500,
    status: "booked",
    journal_entry_id: null,
    booking_suggestion: { account: "2510", account_name: "Skatteskulder" },
    ...values,
  }) as SkattekontoTransactionWithSuggestion;
const TWIN = {
  journal_entry_id: "je-1",
  voucher_series: "A",
  voucher_number: 217,
  entry_date: "2026-11-12",
  description: "Skatt november",
  status: "posted",
};
const COVER = {
  account_number: "1630",
  through_date: "2026-11-30",
  kind: "events_equal",
  event_count: 4,
  event_total: -12000,
  entries: [{ ...TWIN, open_amount: -12000 }],
  entry_count: 1,
};

const calls = {
  onOpenChange: vi.fn(),
  onBooked: vi.fn(),
  onMatch: vi.fn(),
  onLinked: vi.fn(),
};
const show = (children: ReactNode) =>
  act(async () => {
    render(
      <IntlProvider locale="sv" messages={sv}>
        {children}
        <Toaster />
      </IntlProvider>,
    );
  });
const book = (
  values: Partial<SkattekontoTransactionWithSuggestion> = {},
  extra: Partial<ComponentProps<typeof SkattekontoBookDialog>> = {},
) =>
  show(
    <SkattekontoBookDialog
      row={row(values)}
      open
      skattekontoAccount="1630"
      {...calls}
      {...extra}
    />,
  );
const button = (name: string) =>
  screen.getByRole("button", { name }) as HTMLButtonElement;
const press = (name: string) =>
  act(async () => {
    fireEvent.click(button(name));
  });
const says = (text: string | RegExp) => expect(screen.getByText(text));
const refuse = (code: string, extra: object) => () =>
  json({
    data: { results: [{ id: ID, ok: false, error_code: code, ...extra }] },
  });

beforeEach(() => {
  apiFetch.mockImplementation(
    async (path: string, init?: { method?: string }) => {
      const key = `${init?.method ?? "GET"} ${path}`;
      const answer = answers[key];
      if (!answer) throw new Error(`unanswered: ${key}`);
      return answer();
    },
  );
  answers = { [PROBE]: () => json({ data: { candidates: [] } }) };
  window.sessionStorage.clear();
});
afterEach(async () => {
  cleanup();
  vi.clearAllMocks();
  vi.useRealTimers();
});

describe("SkattekontoBookDialog", () => {
  it("shows the kontering and books in the company's series, naming none", async () => {
    const result = { id: ID, ok: true, journal_entry_id: "je-9" };
    answers[BATCH] = () => json({ data: { results: [result] } });
    await book();
    says("1630 mot 2510 Skatteskulder").toBeTruthy();
    expect(screen.getByRole("combobox").textContent).toBe("S");
    says(/kan inte ändras efteråt/).toBeTruthy();
    await press("Bokför");
    expect(sent(BATCH)).toEqual([{ ids: [ID] }]);
    expect(calls.onBooked).toHaveBeenCalledWith(ID, result);
    expect(calls.onOpenChange).toHaveBeenCalledWith(false);
  });

  it("names a moms refund's öre and a rot/rut payout's accounts", async () => {
    await book({
      belopp_skatteverket: 1000.4,
      booking_suggestion: { account: "1650", ore_rounding: 0.4 },
    });
    expect(
      screen.getByText(/1650 krediteras/).textContent?.replace(/\s/g, " "),
    ).toMatch(/krediteras 1 000 kr, skillnaden 0,40 kr/);
    cleanup();
    const leg = {
      amount: 5000,
      recognition: {
        amount: 3000,
        lines: [
          { account_number: "3001" },
          { account_number: "2611" },
          { account_number: "3001" },
        ],
      },
    };
    await book({
      booking_suggestion: {
        account: "1513",
        rot_rut_payout: { request_id: "r", request_name: "Rot 1", leg },
      } as unknown as SkattekontoTransactionWithSuggestion["booking_suggestion"],
    });
    says(/1630 mot 1513, 3001, 2611(?!,)/).toBeTruthy();
    says(/Utbetalningen för Rot 1 är kvittad/).toBeTruthy();
  });

  it("opens on the twin a verifikat already carries: Koppla first, Bokför ändå only with a reason", async () => {
    answers[PROBE] = () => json({ data: { candidates: [TWIN] } });
    answers[BATCH] = () => json({ data: { results: [{ id: ID, ok: true }] } });
    await book();
    says("Händelsen finns redan i bokföringen").toBeTruthy();
    says("A217").toBeTruthy();
    await press("Bokför ändå");
    expect(sent(BATCH)).toEqual([]);
    expect(button("Bokför ändå").disabled).toBe(true);
    fireEvent.change(
      screen.getByLabelText("Varför ska händelsen bokföras en gång till?"),
      { target: { value: " Två betalningar " } },
    );
    await press("Bokför ändå");
    expect(sent(BATCH)).toEqual([
      {
        ids: [ID],
        allow_duplicate_ids: [ID],
        duplicate_reason: "Två betalningar",
      },
    ]);
    cleanup();
    await book();
    await press("Koppla till verifikat");
    expect(calls.onMatch).toHaveBeenCalledOnce();
  });

  it("waits with a twin of a row Skatteverket has not settled", async () => {
    answers[PROBE] = () => json({ data: { candidates: [TWIN] } });
    await book({ status: "upcoming", booking_suggestion: undefined });
    says(/har inte genomfört händelsen än/).toBeTruthy();
    await press("Vänta och koppla senare");
    expect(calls.onOpenChange).toHaveBeenCalledWith(false);
    expect(calls.onMatch).not.toHaveBeenCalled();
  });

  it("turns a cover refusal into the link of every held row", async () => {
    answers[BATCH] = refuse("LEDGER_COVER_EXISTS", { ledger_cover: COVER });
    await book();
    await press("Bokför");
    says("Händelsen ser redan ut att vara bokförd").toBeTruthy();
    says(/de 4 obokförda händelserna/).toBeTruthy();
    await press("Koppla händelserna");
    expect(screen.getByTestId("proposals").textContent).toBe(ID);
  });

  it("ignores a row a bank verifikat already paid", async () => {
    answers[BATCH] = refuse("LEDGER_DIRECT_EXISTS", { ledger_direct: [TWIN] });
    answers[`PATCH ${TX}/${ID}/ignore`] = () => json({ data: {} });
    await book();
    await press("Bokför");
    says(/direkt från banken utan rad på konto 1630/).toBeTruthy();
    await press("Ignorera raden");
    expect(sent(`PATCH ${TX}/${ID}/ignore`)).toEqual([{ is_ignored: true }]);
    expect(calls.onLinked).toHaveBeenCalledOnce();
    expect(await screen.findByText("Raden är ignorerad")).toBeTruthy();
  });

  it("hands over to the draft when only the commit failed, and says any other refusal", async () => {
    answers[BATCH] = refuse("COMMIT_FAILED", {
      journal_entry_id: "je-9",
      error_message: "Perioden är låst",
    });
    await book();
    await press("Bokför");
    expect(push).toHaveBeenCalledWith("/bookkeeping/je-9");
    expect(await screen.findByText("Perioden är låst")).toBeTruthy();

    calls.onOpenChange.mockClear();
    answers[BATCH] = refuse("OTHER", { error_message: "Nej tack" });
    await press("Bokför");
    expect(await screen.findByText("Nej tack")).toBeTruthy();
    expect(calls.onOpenChange).not.toHaveBeenCalled();
  });

  it("opens a draft, or the draft route's own refusal", async () => {
    answers[DRAFT] = () => json({ code: "LEDGER_TWIN_EXISTS" }, 409);
    await book({ booking_suggestion: undefined });
    expect(screen.queryByText(/kan inte ändras efteråt/)).toBeNull();
    await press("Öppna som utkast");
    says("Händelsen finns redan i bokföringen").toBeTruthy();
    await press("Bokför ändå");
    fireEvent.change(screen.getByRole("textbox"), {
      target: { value: "Två gånger" },
    });
    answers[DRAFT] = () => json({ data: { entry: { id: "je-3" } } });
    await press("Bokför ändå");
    expect(sent(DRAFT)).toEqual([
      undefined,
      { allow_duplicate: true, duplicate_reason: "Två gånger" },
    ]);
    expect(push).toHaveBeenCalledWith("/bookkeeping/je-3");
  });

  it("without a rule matches or stages the row for a manual verifikat, asking the ledger first", async () => {
    await book({ booking_suggestion: null });
    says(/Ingen bokföringsregel matchade/).toBeTruthy();
    expect(button("Matcha mot verifikat")).toBeTruthy();
    answers[PROBE] = () =>
      json({ data: { candidates: [], ledger_cover: COVER } });
    await press("Skapa verifikat manuellt");
    expect(push).not.toHaveBeenCalled();
    await press("Skapa manuellt ändå");
    expect(push).toHaveBeenCalledWith(`/bookkeeping?skv_tx=${ID}`);
    expect(takeSkvManualPrefill(ID)).toEqual({
      transactionId: ID,
      date: "2026-11-12",
      text: "Debiterad preliminärskatt",
      amount: -2500,
      account: "1630",
    });
  });

  it("says why an enskild firma's private tax is not offered", async () => {
    await book({
      booking_suggestion: null,
      booking_gate: "requires_employer",
    });
    says(/arbetsgivare dragit från din privata lön/).toBeTruthy();
  });

  it("holds the confirm while the probe runs, and gives up on a hung one", async () => {
    vi.useFakeTimers();
    apiFetch.mockImplementation(
      (_path: string, init: { signal: AbortSignal }) =>
        new Promise((_, reject) => {
          init.signal.addEventListener("abort", () =>
            reject(new Error("aborted")),
          );
        }),
    );
    await book();
    expect(button("Bokför").disabled).toBe(true);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(8000);
    });
    expect(button("Bokför").disabled).toBe(false);
  });
});

describe("SkattekontoMatchDialog", () => {
  const CANDIDATE = {
    ...TWIN,
    matched_amount: 2500,
    matched_side: "credit",
  };
  const matched = { onClose: vi.fn(), onMatched: vi.fn() };
  const match = (rows?: StoredSkattekontoTransaction[]) =>
    show(
      <SkattekontoMatchDialog
        row={rows ? null : row()}
        rows={rows}
        open
        skattekontoAccount="1630"
        {...matched}
      />,
    );

  it("links the row together with the companions a combined candidate names", async () => {
    answers[PROBE] = () =>
      json({
        data: {
          candidates: [
            {
              ...CANDIDATE,
              status: "draft",
              combined_with: [
                {
                  id: "tx-2",
                  transaktionsdatum: "2026-11-12",
                  transaktionstext: "Moms",
                  belopp_skatteverket: -500,
                },
              ],
              combined_total: -3000,
              joins_linked_count: 1,
            },
          ],
        },
      });
    answers[LINK] = () => json({ data: {} });
    await match();
    says("A217").toBeTruthy();
    says("Utkast").toBeTruthy();
    says(/Tillsammans med 1 händelse/).toBeTruthy();
    says(/Redan kopplat till 1 händelse/).toBeTruthy();
    await press("Koppla 2 händelser");
    expect(sent(LINK)).toEqual([
      { journal_entry_id: "je-1", also_transaction_ids: ["tx-2"] },
    ]);
    expect(matched.onMatched).toHaveBeenCalledOnce();
    expect(matched.onClose).toHaveBeenCalledOnce();
    expect(
      await screen.findByText("Transaktion kopplad till verifikat"),
    ).toBeTruthy();
  });

  it("matches ticked rows as one group", async () => {
    const GROUP = `POST ${TX}/group-match-candidates`;
    answers[GROUP] = () => json({ data: { candidates: [CANDIDATE] } });
    answers[LINK] = () =>
      json({ error: { code: "X", message: "Redan kopplad" } }, 409);
    // One array for the dialog's life, as the pages pass their state.
    await match([
      row(),
      row({ id: "tx-2", transaktionstext: "Moms", belopp_skatteverket: 0.1 }),
    ]);
    expect(
      screen.getByText(/2 händelser, summa/).textContent?.replace(/\s/g, " "),
    ).toMatch(/2 499,90 kr/);
    expect(sent(GROUP)).toEqual([{ transaction_ids: [ID, "tx-2"] }]);
    await press("Koppla 2 händelser");
    expect(sent(LINK)).toEqual([
      { journal_entry_id: "je-1", also_transaction_ids: ["tx-2"] },
    ]);
    expect(await screen.findByText("Redan kopplad")).toBeTruthy();
    expect(matched.onMatched).not.toHaveBeenCalled();
  });

  it("points a row a summarised verifikat holds at Matcha manuellt", async () => {
    answers[PROBE] = () =>
      json({ data: { candidates: [], ledger_cover: COVER } });
    await match();
    says(/Händelsen ingår redan i ett verifikat/).toBeTruthy();
    expect(
      screen
        .getByRole("link", { name: "Öppna Matcha manuellt" })
        .getAttribute("href"),
    ).toBe("/reconciliation?account=skattekonto&mode=match");
  });

  it("says a failed search and searches again", async () => {
    answers[PROBE] = () =>
      json({ error: { code: "X", message: "Sökningen gick fel" } }, 500);
    await match();
    says("Kunde inte hämta kandidater").toBeTruthy();
    answers[PROBE] = () => json({ data: { candidates: [] } });
    await press("Försök igen");
    await waitFor(() =>
      says(
        /Hittade inga verifikat med en matchande rad på konto 1630/,
      ).toBeTruthy(),
    );
  });
});
