// @vitest-environment jsdom

import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import type { ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { SalaryBankPaymentPreview } from "@/components/payments/payments-client";
import PaySalaryViaBankDialog from "@/components/salary/PaySalaryViaBankDialog";
import sv from "@/messages/sv.json";

/**
 * Fortknox's own cases; Accounted has no test that renders the dialog. The frame, its account and the signing are
 * banking's (stubs until banking ports them), so they are stood in for here; the payments client is the real one.
 */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
vi.mock("@tanstack/react-router", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@tanstack/react-router")>()),
  Link: ({ to, children }: { to: string; children: ReactNode }) => (
    <a href={to}>{children}</a>
  ),
}));

const setup = vi.hoisted(() => ({
  availability: { signer_known: true },
  usage: null as null | { included_payments: number; payments_sent: number },
  raiseIncluded: () => {},
  accountId: "acc-1",
  account: { bank_name: "SEB" },
  fail: vi.fn(),
}));
const preferred = vi.hoisted(() => vi.fn());
vi.mock("@/components/payments/bank-payment-dialog", () => ({
  useBankPaymentDialog: (_open: boolean, options: unknown) => {
    preferred(options);
    return setup;
  },
  BankPaymentDialogFrame: ({
    phase,
    action,
    signing,
    children,
  }: {
    phase: string;
    action: ReactNode;
    signing: (closeButton: ReactNode) => ReactNode;
    children: ReactNode;
  }) =>
    phase === "preview" ? (
      <div>
        {children}
        {action}
      </div>
    ) : (
      <div>{signing(null)}</div>
    ),
}));
vi.mock("@/components/payments/BankIdSigningFlow", () => ({
  BankIdSigningFlow: ({ orders }: { orders: Array<{ id: string }> }) => (
    <p>signing {orders.map((o) => o.id).join(",")}</p>
  ),
}));

const T = sv.salary_bank_payment;
const TC = sv.salary_correction_payment;

const PREVIEW: SalaryBankPaymentPreview = {
  salary_run_id: "run-1",
  period: "2026-09",
  payment_date: "2026-09-25",
  cash_account_id: "acc-1",
  debtor: { bank_name: "SEB", bic: null },
  currency: "SEK",
  requested_execution_date: "2026-09-24",
  date_moved_from: null,
  reference: "Lön september",
  payees: [
    {
      employee_id: "e1",
      name: "Anna Andersson",
      masked_account: "****9999",
      amount: 25000.5,
      known_account: true,
    },
    {
      employee_id: "e2",
      name: "Bertil Berg",
      masked_account: "****1111",
      amount: 100,
      known_account: false,
    },
  ],
  total: 25100.5,
  zero_payouts: 0,
  in_payment: 0,
  replaces_drafts: 0,
  confirmation_required: null,
  correction: null,
  warnings: [],
};

const answer = (data: unknown) => new Response(JSON.stringify({ data }));
const refuse = (error: unknown) =>
  new Response(JSON.stringify({ error }), { status: 409 });
const sent = () =>
  apiFetch.mock.calls.map(([path, init]) => [path, JSON.parse(init.body)]);

function mount() {
  render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <PaySalaryViaBankDialog
        open
        onOpenChange={() => {}}
        salaryRunId="run-1"
        bookedAccount={{
          cash_account_id: "acc-2",
          name: "Lönekonto",
          ledger_account: "1940",
          iban_last4: null,
        }}
      />
    </IntlProvider>,
  );
}

const signButton = () =>
  screen.findByRole("button", {
    name: /Signera/,
  }) as Promise<HTMLButtonElement>;

beforeEach(() => {
  apiFetch.mockReset();
  setup.fail.mockReset();
  setup.usage = null;
  window.localStorage.clear();
});
afterEach(cleanup);

describe("PaySalaryViaBankDialog", () => {
  it("previews with a dry run, then prepares, approves and signs every payment", async () => {
    apiFetch
      .mockResolvedValueOnce(answer(PREVIEW))
      .mockResolvedValueOnce(
        answer({
          orders: [
            { id: "o1", payee_name: "Anna", amount: "25000.50" },
            { id: "o2", payee_name: "Bertil", amount: "100" },
          ],
        }),
      )
      .mockResolvedValueOnce(answer({ approved: ["o1", "o2"] }));
    mount();
    const sign = await signButton();
    expect(sign.textContent).toContain("2 betalningar");
    expect(preferred).toHaveBeenCalledWith({ preferredAccountId: "acc-2" });
    expect(screen.getAllByText(T.new_account)).toHaveLength(1);
    expect(screen.getByText(/25\s100,50/)).toBeTruthy();
    // Paid from another account than the verifikat credits: said, not refused.
    expect(screen.getByText(/Lönekonto \(1940\)/)).toBeTruthy();
    fireEvent.click(sign);
    expect(await screen.findByText("signing o1,o2")).toBeTruthy();
    const path = "/salary/runs/run-1/payment/pay-via-bank";
    expect(sent()).toEqual([
      [
        path,
        {
          cash_account_id: "acc-1",
          execution_date: null,
          confirmed_unpaid: false,
          dry_run: true,
        },
      ],
      [
        path,
        {
          cash_account_id: "acc-1",
          execution_date: "2026-09-24",
          confirmed_unpaid: false,
        },
      ],
      [
        "/payments/orders/approve",
        { order_ids: ["o1", "o2"], confirmed_payee_invoice_ids: [] },
      ],
    ]);
    expect(window.localStorage.getItem("accounted.bank_payments.account")).toBe(
      "acc-1",
    );
  });

  it("waits for the confirmation that a run with a payment file is unpaid", async () => {
    apiFetch.mockResolvedValueOnce(
      answer({
        ...PREVIEW,
        confirmation_required: {
          status: "approved",
          payment_file_generated_at: "2026-09-20T10:00:00Z",
        },
      }),
    );
    mount();
    const sign = await signButton();
    expect(sign.disabled).toBe(true);
    fireEvent.click(screen.getByRole("checkbox"));
    expect(sign.disabled).toBe(false);
  });

  it("does not sign more payments than the month still takes", async () => {
    setup.usage = { included_payments: 10, payments_sent: 9 };
    apiFetch.mockResolvedValueOnce(answer(PREVIEW));
    mount();
    expect((await signButton()).disabled).toBe(true);
  });

  it("names whom a correction overpaid and says only the difference is paid", async () => {
    apiFetch.mockResolvedValueOnce(
      answer({
        ...PREVIEW,
        correction: {
          corrects_run_id: "run-0",
          overpaid: [{ employee_id: "e3", name: "Cecilia", amount: 300 }],
        },
      }),
    );
    mount();
    expect(await screen.findByText(TC.difference_only)).toBeTruthy();
    expect(screen.getByText(/Cecilia \(300\s?kr\)/)).toBeTruthy();
  });

  it("shows a refusal the person can act on as a line, a correction's own words when nothing is left to pay", async () => {
    apiFetch.mockResolvedValueOnce(
      refuse({
        code: "SALARY_RUN_BANK_PAYMENT_EMPLOYEE_BANK_MISSING",
        details: { employees: [{ name: "Anna" }, { name: "Bertil" }] },
      }),
    );
    mount();
    expect(
      await screen.findByText(/Anna, Bertil saknar clearingnummer/),
    ).toBeTruthy();
    expect(
      screen.getByText(T.open_employees).closest("a")?.getAttribute("href"),
    ).toBe("/salary/employees");
    expect(setup.fail).not.toHaveBeenCalled();
    cleanup();
    apiFetch.mockResolvedValueOnce(
      refuse({
        code: "SALARY_RUN_BANK_PAYMENT_NOTHING_TO_PAY",
        details: { in_payment: 0, correction: { overpaid: [] } },
      }),
    );
    mount();
    expect(await screen.findByText(TC.nothing_to_pay)).toBeTruthy();
    expect(screen.queryByText(T.nothing_to_pay)).toBeNull();
  });

  it("toasts any other failure", async () => {
    apiFetch.mockResolvedValueOnce(refuse({ code: "INTERNAL_ERROR" }));
    mount();
    await waitFor(() =>
      expect(setup.fail).toHaveBeenCalledWith(
        sv.bank_payments.preview_failed_title,
        expect.anything(),
      ),
    );
  });
});
