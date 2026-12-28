// @vitest-environment jsdom
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import type { ReactElement } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import RefundCreditNoteDialog from "@/components/invoices/RefundCreditNoteDialog";
import type { InvoiceWithRelations } from "@/components/invoices/types";
import UncreditInvoiceDialog from "@/components/invoices/UncreditInvoiceDialog";
import { formatCurrency } from "@/lib/utils";
import sv from "@/messages/sv.json";

/**
 * Fortknox-only cases (Accounted had no test that renders these): what "Registrera återbetalning" and "Ångra
 * kreditering" ask the API for, and what they hold back until the answer is known.
 */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({
  apiFetch,
  apiFetcher: apiFetch,
}));
const toast = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast }),
}));
const cash = vi.hoisted(() => ({
  cashAccounts: [
    {
      id: "ca-1",
      ledger_account: "1930",
      name: "Företagskonto",
      is_primary: true,
    },
    {
      id: "ca-2",
      ledger_account: "1940",
      name: "Sparkonto",
      is_primary: false,
    },
  ],
}));
vi.mock("@/lib/reference-data/hooks", () => ({
  useCashAccounts: () => cash,
}));
const companyContext = vi.hoisted(() => ({ company: { id: "co-1" } }));
vi.mock("@/contexts/CompanyContext", () => ({
  useCompany: () => companyContext,
}));
vi.mock("@/components/auth/HrefLink", () => ({
  Link: ({ href, children }: { href: string; children: string }) => (
    <a href={href}>{children}</a>
  ),
}));

const refund = sv.credit_note_refund_dialog;
const detail = sv.invoice_detail;
const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });

let answers: Record<string, Array<() => Response>>;
const bodies = (key: string) =>
  apiFetch.mock.calls
    .filter(([path, init]) => `${init?.method ?? "GET"} ${path}` === key)
    .map(([, init]) => (init.body ? JSON.parse(init.body) : null));

beforeEach(() => {
  answers = {};
  apiFetch.mockImplementation(
    async (path: string, init?: { method?: string }) => {
      const key = `${init?.method ?? "GET"} ${path}`;
      const next = answers[key]?.shift();
      if (!next) throw new Error(`unexpected ${key}`);
      return next();
    },
  );
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

const show = (ui: ReactElement) =>
  render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      {ui}
    </IntlProvider>,
  );
const button = (name: string) =>
  screen.getByRole("button", { name }) as HTMLButtonElement;
const text = () => (document.body.textContent ?? "").replace(/\s/g, " ");
const sek = (amount: number) =>
  formatCurrency(amount, "SEK").replace(/\s/g, " ");

describe("RefundCreditNoteDialog", () => {
  const ORE = "GET /invoices/cn-1/booked-ore";
  const PAID = "POST /invoices/cn-1/mark-paid";
  const onOpenChange = vi.fn();
  const onSuccess = vi.fn();
  const open = (
    over: Partial<InvoiceWithRelations> = {},
    plan = { owed: 999.75, settlesCredit: true },
  ) =>
    show(
      <RefundCreditNoteDialog
        open
        onOpenChange={onOpenChange}
        creditNote={
          {
            id: "cn-1",
            invoice_number: "K-1",
            total: -999.75,
            currency: "SEK",
            journal_entry_id: "je-1",
            payment_cash_account_id: null,
            ...over,
          } as InvoiceWithRelations
        }
        plan={plan}
        onSuccess={onSuccess}
      />,
    );
  const ready = () =>
    waitFor(() => expect(button(refund.confirm).disabled).toBe(false));

  it("refunds what 1510 carries: the credit plus the öre its verifikat booked, from the primary account", async () => {
    answers[ORE] = [() => json({ data: { booked_ore: 0.25 } })];
    answers[PAID] = [() => json({ data: {} })];
    open();
    await ready();
    expect(text()).toContain(sek(1000));
    fireEvent.click(button(refund.confirm));
    await waitFor(() => expect(onSuccess).toHaveBeenCalledTimes(1));
    expect(onOpenChange).toHaveBeenCalledWith(false);
    expect(bodies(PAID)).toEqual([
      {
        payment_date: expect.stringMatching(/^\d{4}-\d{2}-\d{2}$/),
        lines: [
          { account_number: "1510", debit_amount: 1000, credit_amount: 0 },
          { account_number: "1930", debit_amount: 0, credit_amount: 1000 },
        ],
      },
    ]);
  });

  it("starts on the account the credit note names, and reads no öre for whole kronor", async () => {
    answers[PAID] = [() => json({ data: {} })];
    open(
      { total: -500, payment_cash_account_id: "ca-2" },
      { owed: 500, settlesCredit: true },
    );
    await ready();
    fireEvent.click(button(refund.confirm));
    await waitFor(() => expect(onSuccess).toHaveBeenCalled());
    expect(bodies(ORE)).toEqual([]);
    expect(bodies(PAID)[0].lines[1]).toEqual({
      account_number: "1940",
      debit_amount: 0,
      credit_amount: 500,
    });
  });

  it("shows no amount and books nothing when the öre could not be read", async () => {
    answers[ORE] = [() => json({ error: "connection reset" }, 500)];
    open();
    await waitFor(() => expect(text()).toContain(refund.ore_read_failed));
    expect(button(refund.confirm).disabled).toBe(true);
    expect(text()).not.toContain(sek(999.75));
  });

  it("names the verifikat that looks like the refund, and books only when told to anyway", async () => {
    answers[ORE] = [() => json({ data: { booked_ore: 0 } })];
    answers[PAID] = [
      () =>
        json(
          {
            error: {
              code: "CREDIT_NOTE_REFUND_LIKELY_BOOKED",
              details: {
                candidates: [
                  {
                    journal_entry_id: "je-9",
                    entry_date: "2026-09-15",
                    voucher: "A12",
                  },
                  {
                    journal_entry_id: "je-10",
                    entry_date: "2026-09-16",
                    voucher: null,
                  },
                ],
              },
            },
          },
          409,
        ),
      () => json({ data: {} }),
    ];
    open();
    await ready();
    fireEvent.click(button(refund.confirm));
    await waitFor(() => expect(text()).toContain("(A12, 2026-09-16)"));
    expect(onSuccess).not.toHaveBeenCalled();
    fireEvent.click(button(refund.book_anyway));
    await waitFor(() => expect(onSuccess).toHaveBeenCalled());
    expect(bodies(PAID).map((b) => b.force)).toEqual([undefined, true]);
  });

  it("keeps the dialog open with the reason when the API refuses", async () => {
    answers[ORE] = [() => json({ data: { booked_ore: 0 } })];
    answers[PAID] = [
      () =>
        json(
          {
            error: {
              code: "PERIOD_LOCKED",
              message: "Perioden är låst.",
              message_en: "The period is locked.",
            },
          },
          400,
        ),
    ];
    open();
    await ready();
    fireEvent.click(button(refund.confirm));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        expect.objectContaining({
          title: refund.failed_title,
          variant: "destructive",
        }),
      ),
    );
    expect(onOpenChange).not.toHaveBeenCalled();
    expect(onSuccess).not.toHaveBeenCalled();
  });
});

describe("UncreditInvoiceDialog", () => {
  const UNCREDIT = "POST /invoices/inv-1/uncredit";
  const onOpenChange = vi.fn();
  const onUncredited = vi.fn();
  const preview = {
    changed: true,
    credit_note_number: "K-1",
    attestation_required: false,
    posts_storno: true,
    credit_voucher: "A7",
    storno_date: "2026-09-10",
    restored_status: "sent",
  };
  const open = () =>
    show(
      <UncreditInvoiceDialog
        invoice={{ id: "inv-1", invoice_number: "F-1" }}
        copyHref="/invoices/new?copy=inv-1"
        open
        onOpenChange={onOpenChange}
        onUncredited={onUncredited}
      />,
    );

  it("says what the dry run answered, then uncredits", async () => {
    answers[UNCREDIT] = [
      () => json({ data: preview }),
      () => json({ data: preview }),
    ];
    open();
    await waitFor(() => expect(text()).toContain("verifikation A7"));
    expect(text()).toContain(`status ${sv.invoices.status_sent}`);
    fireEvent.click(button(detail.uncredit_confirm));
    await waitFor(() => expect(onUncredited).toHaveBeenCalledTimes(1));
    expect(bodies(UNCREDIT)).toEqual([{ dry_run: true }, {}]);
    expect(onOpenChange).toHaveBeenCalledWith(false);
    expect(toast).toHaveBeenCalledWith(
      expect.objectContaining({ title: detail.uncredit_success_title }),
    );
  });

  it("holds the confirm until the person attests that the credit note never reached the customer", async () => {
    answers[UNCREDIT] = [
      () => json({ data: { ...preview, attestation_required: true } }),
      () => json({ data: preview }),
    ];
    open();
    const attest = await screen.findByRole("checkbox");
    expect(button(detail.uncredit_confirm).disabled).toBe(true);
    fireEvent.click(attest);
    fireEvent.click(button(detail.uncredit_confirm));
    await waitFor(() => expect(onUncredited).toHaveBeenCalled());
    expect(bodies(UNCREDIT)[1]).toEqual({ attest_not_delivered: true });
  });

  it.each([
    [
      "INVOICE_UNCREDIT_NOT_REVERSIBLE",
      { reason: "customer_loss" },
      detail.uncredit_not_reversible_customer_loss,
      true,
    ],
    ["INVOICE_UNCREDIT_DELIVERED", undefined, null, true],
    ["PERIOD_LOCKED", undefined, null, false],
  ])(
    "a %s refusal cannot be confirmed and offers a copy only when that is the way out",
    async (code, details, message, copy) => {
      answers[UNCREDIT] = [
        () =>
          json(
            { error: { code, message: "Nej.", message_en: "No.", details } },
            409,
          ),
      ];
      open();
      await waitFor(() =>
        expect(text()).not.toContain(detail.uncredit_loading),
      );
      if (message) expect(text()).toContain(message);
      expect(
        screen.queryByRole("button", { name: detail.uncredit_confirm }),
      ).toBeNull();
      const link = screen.queryByRole("link", { name: detail.copy_invoice });
      expect(link?.getAttribute("href") ?? null).toBe(
        copy ? "/invoices/new?copy=inv-1" : null,
      );
    },
  );

  it("an invoice that is no longer credited has nothing to undo", async () => {
    answers[UNCREDIT] = [() => json({ data: { ...preview, changed: false } })];
    open();
    await waitFor(() => expect(text()).toContain(detail.uncredit_not_credited));
    expect(
      screen.queryByRole("button", { name: detail.uncredit_confirm }),
    ).toBeNull();
  });
});
