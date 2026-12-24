// @vitest-environment jsdom
import { TooltipProvider } from "@fortknox/ui/components/tooltip";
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
import sv from "@/messages/sv.json";
import { PayDeclarationViaBankButton } from "./PayDeclarationViaBankButton";
import { PaymentsVerificationLine } from "./PaymentsVerificationLine";
import PaySkattekontoViaBankDialog from "./PaySkattekontoViaBankDialog";
import PayViaBankDialog from "./PayViaBankDialog";
import type { PaymentOrder } from "./payments-client";

/**
 * Fortknox-only cases (banking.web.10; Accounted tests only the account choice and the bank days of these files): the
 * Betala via banken dialogs, against the API paths and bodies they send.
 */

const toastMock = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast: toastMock }),
}));
vi.mock("@/lib/hooks/use-can-write", () => ({
  useCanWrite: () => ({ canWrite: true }),
}));
vi.mock("@tanstack/react-router", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@tanstack/react-router")>()),
  Link: ({ to, children }: { to: string; children: ReactNode }) => (
    <a href={to}>{children}</a>
  ),
}));

interface Call {
  path: string;
  method: string;
  body: Record<string, unknown> | null;
}
let calls: Call[] = [];
let answers: Record<string, (body: Call["body"]) => Response> = {};
vi.mock("@/lib/extensions/api-fetch", () => ({
  apiFetch: async (
    path: string,
    init: { method?: string; body?: string } = {},
  ) => {
    const method = init.method ?? "GET";
    const body = init.body ? JSON.parse(init.body) : null;
    calls.push({ path, method, body });
    return (
      answers[`${method} ${path}`]?.(body) ??
      Response.json({ error: { code: "NOT_FOUND" } }, { status: 404 })
    );
  },
}));

const t = sv.bank_payments;
const ts = sv.skattekonto_bank_payment;
const SIGN_ONE = "Signera betalningen med BankID";

function show(node: ReactNode) {
  return render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <TooltipProvider>{node}</TooltipProvider>
    </IntlProvider>,
  );
}
const button = (name: string) =>
  screen.getByRole("button", { name }) as HTMLButtonElement;
const enabled = (name: string) =>
  waitFor(() => {
    expect(button(name).disabled).toBe(false);
    return button(name);
  });
const posts = (path: string) =>
  calls.filter((c) => c.method === "POST" && c.path === path);
const data = (value: unknown) => () => Response.json({ data: value });

const account = (id: string, over: object = {}) => ({
  id,
  name: `Konto ${id}`,
  ledger_account: id === "savings" ? "1931" : "1930",
  iban: "SE4550000000058398257466",
  bank_name: "SEB",
  payable: true,
  reason: null,
  account_context: "private",
  is_primary: id === "checking",
  ...over,
});
const availability = (over: object = {}) => ({
  available: true,
  reason: null,
  provider: "open_payments",
  accounts: [account("savings"), account("checking")],
  signer_known: true,
  verification: null,
  ...over,
});
const usage = (remaining: number) => ({
  period: "2026-12",
  payments_sent: 0,
  accounts_used: 0,
  included_payments: 10,
  included_accounts: 1,
  remaining_payments: remaining,
  extra_payments: 0,
  extra_accounts: 0,
});

function order(id: string, over: Partial<PaymentOrder> = {}): PaymentOrder {
  return {
    id,
    supplier_invoice_id: `inv-${id}`,
    status: "draft",
    amount: 100,
    currency: "SEK",
    requested_execution_date: "2026-12-28",
    payee_type: "bankgiro",
    payee_bankgiro: "50501055",
    payee_name: `Leverantör ${id}`,
    payee_check: "known",
    payee_source: "supplier",
    reference_type: "ocr",
    reference: "4400112233",
    supplier_invoice: null,
    ...over,
  } as PaymentOrder;
}

beforeEach(() => {
  calls = [];
  toastMock.mockReset();
  window.localStorage.clear();
  answers = {
    "GET /payments/availability": data(availability()),
    "GET /payments/usage": data(usage(10)),
    "POST /payments/orders/approve": data({ approved: [] }),
  };
});
afterEach(cleanup);

describe("Betala via banken, supplier invoices", () => {
  const line = (id: string) => ({
    supplier_invoice_id: `inv-${id}`,
    supplier_name: `Leverantör ${id}`,
    supplier_invoice_number: `F-${id}`,
    amount: 100,
    currency: "SEK",
    requested_execution_date: "2026-12-28",
    date_moved_from: null,
    payee: { type: "bankgiro", label: "BG 5050-1055", source: "supplier" },
    reference: { type: "ocr", value: "4400112233" },
    warnings: [],
    alternative_payee: null,
  });
  function prepares(orders: PaymentOrder[], skipped: object[] = []) {
    answers["POST /payments/orders"] = (body) =>
      Response.json({
        data: body?.dry_run
          ? {
              cash_account_id: "savings",
              debtor: { bank_name: "SEB", bic: null },
              lines: orders.map((o) => line(o.id)),
              skipped,
              total_amount: 100 * orders.length,
              currency: "SEK",
              replaces_drafts: 0,
            }
          : { orders, skipped, warnings: [] },
      });
  }
  function dialog(ids: string[], onDone = vi.fn(), onOpenChange = vi.fn()) {
    show(
      <PayViaBankDialog
        open
        onOpenChange={onOpenChange}
        invoiceIds={ids}
        invoiceLabelById={new Map([["inv-x", "Elbolaget 77"]])}
        onDone={onDone}
      />,
    );
    return { onDone, onOpenChange };
  }

  it("prepares, approves and starts the signing in one press, from the account picked", async () => {
    prepares([order("a"), order("b")]);
    const { onDone } = dialog(["inv-a", "inv-b"]);
    fireEvent.change(await screen.findByLabelText(t.account_label), {
      target: { value: "checking" },
    });
    await waitFor(() =>
      expect(posts("/payments/orders").at(-1)?.body).toMatchObject({
        supplier_invoice_ids: ["inv-a", "inv-b"],
        cash_account_id: "checking",
        dry_run: true,
      }),
    );
    fireEvent.click(await enabled("Signera 2 betalningar med BankID"));
    await waitFor(() =>
      expect(posts("/payments/signing")[0]?.body).toMatchObject({
        order_ids: ["a", "b"],
      }),
    );
    const written = posts("/payments/orders").filter((c) => !c.body?.dry_run);
    expect(written.map((c) => c.body?.cash_account_id)).toEqual(["checking"]);
    expect(posts("/payments/orders/approve").map((c) => c.body)).toEqual([
      { order_ids: ["a", "b"], confirmed_payee_invoice_ids: [] },
    ]);
    expect(window.localStorage.getItem("accounted.bank_payments.account")).toBe(
      "checking",
    );
    expect(onDone).not.toHaveBeenCalled();
  });

  it("holds the approval until a changed account is confirmed, and tells the page on closing", async () => {
    prepares([order("a", { payee_check: "changed" }), order("b")]);
    const { onDone, onOpenChange } = dialog(["inv-a", "inv-b"]);
    fireEvent.click(await enabled("Signera 2 betalningar med BankID"));
    await screen.findByText(t.title_confirm);
    expect(posts("/payments/orders/approve")).toEqual([]);
    expect(button(t.confirm_and_sign).disabled).toBe(true);
    fireEvent.click(screen.getByRole("checkbox"));
    fireEvent.click(button(t.confirm_and_sign));
    await waitFor(() =>
      expect(posts("/payments/orders/approve")[0]?.body).toEqual({
        order_ids: ["a", "b"],
        confirmed_payee_invoice_ids: ["inv-a"],
      }),
    );
    await waitFor(() => expect(posts("/payments/signing")).toHaveLength(1));
    fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(onDone).toHaveBeenCalledOnce();
  });

  it("shows Bankgirot's name for a first payment before it is signed", async () => {
    prepares([order("a", { payee_check: "new" })]);
    answers[
      "GET /payments/creditor-lookup?giro=50501055&type=bankgiro&ocr=4400112233"
    ] = data({
      enabled: true,
      available: true,
      reason: null,
      creditor_name: "Annat Namn AB",
      ocr_valid: false,
      warnings: [],
    });
    dialog(["inv-a"]);
    fireEvent.click(await enabled(SIGN_ONE));
    await screen.findByText(
      "Namnet hos Bankgirot (Annat Namn AB) skiljer sig från leverantören (Leverantör a)",
    );
    expect(screen.getByText(t.ocr_not_accepted)).toBeTruthy();
    expect(posts("/payments/orders/approve")).toEqual([]);
    fireEvent.click(button(t.confirm_and_sign));
    await waitFor(() =>
      expect(posts("/payments/orders/approve")[0]?.body).toEqual({
        order_ids: ["a"],
        confirmed_payee_invoice_ids: ["inv-a"],
      }),
    );
  });

  it("names what cannot be paid and why, and offers no signing", async () => {
    answers["POST /payments/orders"] = () =>
      Response.json(
        {
          error: {
            code: "PAYMENT_ORDERS_INELIGIBLE",
            details: {
              skipped: [
                {
                  supplier_invoice_id: "inv-x",
                  reason: "already_in_payment",
                },
              ],
            },
          },
        },
        { status: 409 },
      );
    dialog(["inv-x"]);
    await screen.findByText(t.nothing_to_pay);
    expect(screen.getByRole("listitem").textContent).toBe(
      `Elbolaget 77: ${t.skip_already_in_payment} ${t.open_payments_page}`,
    );
    expect(screen.getByRole("link").getAttribute("href")).toBe("/payments");
    expect(screen.queryByRole("button", { name: SIGN_ONE })).toBeNull();
    expect(toastMock).not.toHaveBeenCalled();
  });

  it("signs nothing past the month's cap", async () => {
    prepares([order("a"), order("b")]);
    answers["GET /payments/usage"] = data(usage(1));
    dialog(["inv-a", "inv-b"]);
    const sign = await screen.findByRole("button", {
      name: "Signera 2 betalningar med BankID",
    });
    await waitFor(() =>
      expect(calls.some((c) => c.path === "/payments/usage")).toBe(true),
    );
    await waitFor(() => expect(sign.closest("button")?.disabled).toBe(true));
    fireEvent.click(sign);
    expect(posts("/payments/orders").every((c) => c.body?.dry_run)).toBe(true);
  });

  it("names a bank the payments cannot leave from", async () => {
    answers["GET /payments/availability"] = data(
      availability({
        accounts: [
          account("checking", {
            payable: false,
            reason: "bank_not_supported",
            bank_name: "Avanza",
          }),
        ],
      }),
    );
    dialog(["inv-a"]);
    await screen.findByText(
      t.account_none_bank_not_supported.replace("{bank}", "Avanza"),
    );
    expect(posts("/payments/orders")).toEqual([]);
  });
});

describe("Betala via banken, the skattekonto", () => {
  const PATH = "/payments/orders/skattekonto";
  const preview = (over: object = {}) => ({
    cash_account_id: "checking",
    debtor: { bank_name: "SEB", bic: null },
    amount: 1250.5,
    currency: "SEK",
    requested_execution_date: "2027-01-11",
    date_moved_from: null,
    due: null,
    payee: { type: "bankgiro", label: "BG 5050-1055", name: "Skatteverket" },
    reference: { type: "ocr", value: "1655566778899" },
    warnings: [],
    replaces_drafts: 0,
    source: null,
    balance: null,
    ...over,
  });
  function serves(answer: (body: Call["body"]) => object) {
    answers[`POST ${PATH}`] = (body) =>
      Response.json({
        data: body?.dry_run
          ? answer(body)
          : {
              order: order("tax", { payee_name: "Skatteverket" }),
              warnings: [],
              replaced_draft_ids: [],
            },
      });
  }
  const amountField = () =>
    screen.getByLabelText(ts.amount_label) as HTMLInputElement;

  it("opens on the primary account, leaves the amount to the server and signs what it showed", async () => {
    window.localStorage.setItem("accounted.bank_payments.account", "savings");
    serves(() => preview());
    show(<PaySkattekontoViaBankDialog open onOpenChange={vi.fn()} />);
    const sign = await enabled(SIGN_ONE);
    expect(posts(PATH)[0]?.body).toEqual({
      cash_account_id: "checking",
      amount: null,
      execution_date: null,
      dry_run: true,
    });
    expect(amountField().value).toBe("1 250,50".replace(" ", "\u00a0"));
    expect(screen.getByText("1655566778899")).toBeTruthy();
    fireEvent.click(sign);
    await waitFor(() =>
      expect(posts("/payments/signing")[0]?.body).toMatchObject({
        order_ids: ["tax"],
      }),
    );
    expect(posts(PATH).at(-1)?.body).toEqual({
      cash_account_id: "checking",
      amount: 1250.5,
      execution_date: "2027-01-11",
    });
    expect(posts("/payments/orders/approve")[0]?.body).toEqual({
      order_ids: ["tax"],
      confirmed_payee_invoice_ids: [],
    });
  });

  it("holds the signing while the preview says another amount than the field", async () => {
    serves((body) => preview({ amount: body?.amount ?? 1250.5 }));
    show(<PaySkattekontoViaBankDialog open onOpenChange={vi.fn()} />);
    await enabled(SIGN_ONE);
    fireEvent.change(amountField(), { target: { value: "2 000,25" } });
    expect(button(SIGN_ONE).disabled).toBe(true);
    await enabled(SIGN_ONE);
    expect(posts(PATH).at(-1)?.body).toMatchObject({
      amount: 2000.25,
      dry_run: true,
    });
    fireEvent.change(amountField(), { target: { value: "0" } });
    expect(screen.getByText(ts.amount_invalid)).toBeTruthy();
    expect(button(SIGN_ONE).disabled).toBe(true);
  });

  it("says when the money leaves another account than the inbetalning is booked against", async () => {
    serves(() => preview());
    show(<PaySkattekontoViaBankDialog open onOpenChange={vi.fn()} />);
    const picker = await screen.findByLabelText(t.account_label);
    const line = /^Inbetalningen till skattekontot bokförs mot/;
    expect(screen.queryByText(line)).toBeNull();
    fireEvent.change(picker, { target: { value: "savings" } });
    expect(screen.getByText(line).textContent).toContain("Konto checking");
  });

  it("pays everything due the same day, and goes back to the one declaration", async () => {
    const agi = { source: "agi", period: "2026-12", amount: 3000 };
    const vat = { source: "vat_declaration", period: "2026-11", amount: 1000 };
    serves((body) =>
      body?.source === "due_date"
        ? preview({
            amount: 4000,
            combined: {
              due_date: "2027-01-12",
              total: 4000,
              components: [vat, agi],
              excluded: [],
            },
          })
        : preview({
            amount: 1000,
            warnings: [
              {
                code: "same_due_date_parts",
                due: "2027-01-12",
                parts: [agi],
                total: 4000,
              },
            ],
          }),
    );
    show(
      <PaySkattekontoViaBankDialog
        open
        onOpenChange={vi.fn()}
        source={{
          source: "vat_declaration",
          period_type: "monthly",
          year: 2026,
          period: 11,
        }}
      />,
    );
    fireEvent.click(
      await screen.findByRole("button", { name: /^Betala allt som förfaller/ }),
    );
    fireEvent.click(
      await screen.findByRole("button", { name: ts.pay_only_this }),
    );
    await screen.findByRole("button", { name: /^Betala allt som förfaller/ });
    expect(posts(PATH).map((c) => [c.body?.source, c.body?.due_date])).toEqual([
      ["vat_declaration", undefined],
      ["due_date", "2027-01-12"],
      ["vat_declaration", undefined],
    ]);
  });

  it("says a refusal where the person can act on it, with its reason", async () => {
    answers[`POST ${PATH}`] = () =>
      Response.json(
        {
          error: {
            code: "SKATTEKONTO_PAYMENT_NOTHING_DUE",
            details: { reason: "refund" },
          },
        },
        { status: 409 },
      );
    show(<PaySkattekontoViaBankDialog open onOpenChange={vi.fn()} />);
    await screen.findByText(ts.nothing_due_refund);
    expect(toastMock).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: SIGN_ONE })).toBeNull();
  });

  it("is offered beside a declaration only where bank payments are switched on", async () => {
    serves(() => preview());
    const source = { source: "agi", year: 2026, month: 12 } as const;
    answers["GET /payments/availability"] = data(
      availability({ available: false }),
    );
    show(<PayDeclarationViaBankButton source={source} prompt="Att betala" />);
    await waitFor(() => expect(calls).toHaveLength(1));
    expect(screen.queryByText("Att betala")).toBeNull();
    cleanup();
    answers["GET /payments/availability"] = data(availability());
    show(<PayDeclarationViaBankButton source={source} prompt="Att betala" />);
    fireEvent.click(
      await screen.findByRole("button", { name: ts.pay_via_bank }),
    );
    await waitFor(() =>
      expect(posts(PATH)[0]?.body).toMatchObject({ ...source, dry_run: true }),
    );
  });
});

describe("the company's verification beside a payment", () => {
  const verification = {
    status: "unknown",
    valid_until: null,
    state: "not_started",
    link_expires_at: null,
    checked_at: null,
  } as const;

  it("starts the form, then waits with the way back to it", async () => {
    answers["POST /payments/verification"] = data({
      url: "https://provider.example/form",
      expires_at: "2026-12-25T10:00:00Z",
      state: "form_open",
    });
    const opened = vi.spyOn(window, "open").mockReturnValue(null);
    const onChange = vi.fn();
    show(
      <PaymentsVerificationLine
        verification={verification}
        compact
        onChange={onChange}
      />,
    );
    expect(screen.getByText(t.verification_needed_short)).toBeTruthy();
    fireEvent.click(button(t.verify_company));
    await screen.findByText(t.verification_pending_short);
    expect(onChange).toHaveBeenCalledWith(
      expect.objectContaining({ state: "form_open" }),
    );
    fireEvent.click(button(t.open_verification_form));
    expect(opened.mock.calls.map(([url]) => url)).toEqual([
      "https://provider.example/form",
      "https://provider.example/form",
    ]);
    opened.mockRestore();
  });

  it("says nothing once the company is verified", () => {
    show(
      <PaymentsVerificationLine
        verification={{ ...verification, status: "valid", state: "valid" }}
      />,
    );
    expect(screen.queryByRole("button")).toBeNull();
    expect(screen.queryByRole("status")).toBeNull();
  });
});
