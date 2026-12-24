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
import { ApprovePaymentOrdersDialog } from "./ApprovePaymentOrdersDialog";
import {
  BankHeldPaymentNotes,
  readBankHeldPaymentSentences,
  useBankHeldPaymentWarnings,
} from "./BankHeldPaymentNotes";
import { BankIdSigningFlow } from "./BankIdSigningFlow";
import type { PaymentOrder } from "./payments-client";

/**
 * Fortknox-only cases (banking.web.09; Accounted tests only signingFinished of these files): the payments the bank
 * holds, Godkänn and the BankID signing, against the API paths and bodies they send.
 */

const toastMock = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast: toastMock }),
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
  body: unknown;
}
let calls: Call[] = [];
let answers: Record<string, () => Response> = {};
vi.mock("@/lib/extensions/api-fetch", () => ({
  apiFetch: async (
    path: string,
    init: { method?: string; body?: string } = {},
  ) => {
    const method = init.method ?? "GET";
    calls.push({
      path,
      method,
      body: init.body ? JSON.parse(init.body) : null,
    });
    return (
      answers[`${method} ${path}`]?.() ??
      Response.json({ error: { code: "NOT_FOUND" } }, { status: 404 })
    );
  },
}));

const t = sv.bank_payments;

function show(node: ReactNode) {
  return render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <TooltipProvider>{node}</TooltipProvider>
    </IntlProvider>,
  );
}
const button = (name: string) =>
  screen.getByRole("button", { name }) as HTMLButtonElement;
const posts = () => calls.filter((c) => c.method === "POST");

beforeEach(() => {
  calls = [];
  answers = {};
  toastMock.mockReset();
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("payments the bank holds", () => {
  const warning = (code: string, invoice: string) => ({
    code,
    message_sv: `sv ${invoice}`,
    message_en: `en ${invoice}`,
    payment_order_id: `order-${invoice}`,
    supplier_invoice_id: invoice,
  });
  const path = (ids: string) =>
    `GET /supplier-invoices/bank-held-payments?${new URLSearchParams({ ids, via: "other" })}`;

  function Notes({ ids }: { ids: string[] }) {
    const held = useBankHeldPaymentWarnings(ids, "other");
    return (
      <>
        <BankHeldPaymentNotes warnings={held.warnings} failed={held.failed} />
        <output>{held.pending ? "pending" : "answered"}</output>
      </>
    );
  }

  it("says each held payment, with the way to Betalningar for a signed one only", async () => {
    answers[path("a,b")] = () =>
      Response.json({
        data: {
          warnings: [
            warning("SI_SIGNED_BANK_PAYMENT", "a"),
            warning("SI_UNSIGNED_BANK_PAYMENT", "b"),
          ],
          failed: false,
        },
      });
    show(<Notes ids={["a", "b", "a"]} />);
    expect(screen.getByText("pending")).toBeTruthy();
    await screen.findByText("sv a");
    expect(screen.getByText("sv b")).toBeTruthy();
    expect(screen.getByText("answered")).toBeTruthy();
    const links = screen.getAllByRole("link");
    expect(links.map((l) => l.getAttribute("href"))).toEqual(["/payments"]);
  });

  it("says a check that did not run, and asks nothing without invoices", async () => {
    show(<Notes ids={["a"]} />);
    await screen.findByText(sv.bank_held_payment.check_failed);
    cleanup();
    calls = [];
    show(<Notes ids={[]} />);
    expect(screen.getByText("answered")).toBeTruthy();
    expect(screen.queryByTestId("bank-held-payment-notes")).toBeNull();
    expect(calls).toEqual([]);
  });

  it("gives a confirm its sentences in the reader's language", async () => {
    answers[path("a")] = () =>
      Response.json({
        data: { warnings: [warning("SI_SIGNED_BANK_PAYMENT", "a")] },
      });
    expect(
      await readBankHeldPaymentSentences(["a"], "other", "en", "failed"),
    ).toEqual(["en a"]);
    expect(
      await readBankHeldPaymentSentences(["x"], "other", "sv", "failed"),
    ).toEqual(["failed"]);
  });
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

describe("Godkänn", () => {
  it("holds the approval until a new account is confirmed, and sends whose", async () => {
    answers["POST /payments/orders/approve"] = () =>
      Response.json({ data: { approved: ["o1", "o2"] } });
    const onApproved = vi.fn();
    const onOpenChange = vi.fn();
    show(
      <ApprovePaymentOrdersDialog
        orders={[order("o1"), order("o2", { payee_check: "new" })]}
        onApproved={onApproved}
        onOpenChange={onOpenChange}
      />,
    );
    const submit = screen
      .getAllByRole("button")
      .find((b) => b.textContent?.startsWith("Godkänn")) as HTMLButtonElement;
    expect(submit.disabled).toBe(true);
    fireEvent.click(screen.getByRole("checkbox"));
    expect(submit.disabled).toBe(false);
    fireEvent.click(submit);
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(onApproved).toHaveBeenCalledOnce();
    expect(posts()).toEqual([
      {
        path: "/payments/orders/approve",
        method: "POST",
        body: {
          order_ids: ["o1", "o2"],
          confirmed_payee_invoice_ids: ["inv-o2"],
        },
      },
    ]);
  });

  it("hands only the approved orders on when someone else signs", async () => {
    answers["POST /payments/orders/approve"] = () =>
      Response.json({ data: { approved: ["o2"] } });
    const onRequestSignature = vi.fn();
    show(
      <ApprovePaymentOrdersDialog
        orders={[order("o1"), order("o2")]}
        onApproved={vi.fn()}
        onOpenChange={vi.fn()}
        onRequestSignature={onRequestSignature}
      />,
    );
    fireEvent.click(button(sv.payment_signing_link.approve_and_request));
    await waitFor(() => expect(onRequestSignature).toHaveBeenCalledOnce());
    expect(onRequestSignature.mock.calls[0]?.[0]).toMatchObject([
      { id: "o2", status: "approved" },
    ]);
  });

  it("stays open with the reason when the server refuses", async () => {
    const onOpenChange = vi.fn();
    show(
      <ApprovePaymentOrdersDialog
        orders={[order("o1"), order("o2")]}
        onApproved={vi.fn()}
        onOpenChange={onOpenChange}
      />,
    );
    fireEvent.click(
      screen
        .getAllByRole("button")
        .find((b) => b.textContent?.startsWith("Godkänn")) as HTMLElement,
    );
    await waitFor(() =>
      expect(toastMock).toHaveBeenCalledWith(
        expect.objectContaining({
          title: t.approve_failed_title,
          variant: "destructive",
        }),
      ),
    );
    expect(onOpenChange).not.toHaveBeenCalled();
  });
});

describe("Signera", () => {
  const ORDERS = [
    { id: "o1", payee_name: "Derome Bygg AB", amount: 737.5, currency: "SEK" },
  ];
  const view = (over: object) => ({
    batch_id: "batch-1",
    status: "awaiting_signature",
    challenge: null,
    failure_code: null,
    step: null,
    orders: [],
    ...over,
  });
  const QR = {
    approach: "decoupled",
    autostartToken: null,
    qrData: "bankid.1",
    qrImage: null,
    redirectUrl: null,
  };

  it("signs as the typed personnummer, polls the bank and shows where the payment stands", async () => {
    answers["POST /payments/signing"] = () =>
      Response.json({ data: view({ challenge: QR }) });
    answers["POST /payments/signing/batch-1/poll"] = () =>
      Response.json({
        data: view({
          status: "signed",
          orders: [{ id: "o1", status: "rejected", outcome_unknown: false }],
        }),
      });
    const onSentToBank = vi.fn();
    const onStageChange = vi.fn();
    show(
      <BankIdSigningFlow
        orders={ORDERS}
        signerKnown={false}
        closeButton={null}
        onSentToBank={onSentToBank}
        onStageChange={onStageChange}
      />,
    );
    expect(button(t.method_qr).disabled).toBe(true);
    fireEvent.change(screen.getByLabelText(t.personal_number_label), {
      target: { value: "19900101-1239" },
    });
    fireEvent.click(button(t.method_qr));
    await screen.findByRole("img", { name: t.qr_label });
    expect(onSentToBank).toHaveBeenCalledOnce();
    await screen.findByText(t.status_rejected, {}, { timeout: 3000 });
    expect(onStageChange.mock.calls.map(([s]) => s)).toEqual([
      "signing",
      "done",
    ]);
    expect(posts().slice(0, 2)).toEqual([
      {
        path: "/payments/signing",
        method: "POST",
        body: {
          order_ids: ["o1"],
          method: "qr",
          personal_number: "19900101-1239",
        },
      },
      {
        path: "/payments/signing/batch-1/poll",
        method: "POST",
        body: { personal_number: "19900101-1239" },
      },
    ]);
  });

  it("signs anew over the orders the server let go when the BankID ended unsigned", async () => {
    let starts = 0;
    answers["POST /payments/signing"] = () => {
      starts += 1;
      return Response.json({
        data:
          starts === 1
            ? view({ challenge: QR })
            : view({ batch_id: "batch-2", challenge: QR }),
      });
    };
    answers["POST /payments/signing/batch-1/poll"] = () =>
      Response.json({
        data: view({
          status: "failed",
          failure_code: "SIGNING_SESSION_EXPIRED",
          sign_anew: ["o1"],
        }),
      });
    show(<BankIdSigningFlow orders={ORDERS} signerKnown closeButton={null} />);
    fireEvent.click(button(t.method_qr));
    fireEvent.click(
      await screen.findByRole(
        "button",
        { name: t.try_again },
        { timeout: 3000 },
      ),
    );
    await waitFor(() => expect(starts).toBe(2));
    expect(posts().some((c) => c.path.endsWith("/restart"))).toBe(false);
  });

  it("names the missing verification and starts it from the refusal", async () => {
    answers["POST /payments/signing"] = () =>
      Response.json(
        { error: { code: "PAYMENT_COMPANY_VERIFICATION_REQUIRED" } },
        { status: 409 },
      );
    answers["POST /payments/verification"] = () =>
      Response.json({
        data: { url: "https://form", expires_at: "x", state: "form_open" },
      });
    const openWindow = vi.fn();
    vi.stubGlobal("open", openWindow);
    show(<BankIdSigningFlow orders={ORDERS} signerKnown closeButton={null} />);
    fireEvent.click(button(t.method_qr));
    await screen.findByText(t.verify_required);
    expect(calls.map((c) => c.path)).toContain(
      "/payments/verification?refresh=1",
    );
    fireEvent.click(button(t.verify_company));
    await waitFor(() =>
      expect(openWindow).toHaveBeenCalledWith(
        "https://form",
        "_blank",
        "noopener,noreferrer",
      ),
    );
  });

  it("sends the browser to a bank that signs on its own page, and waits for the answer on the way back", async () => {
    answers["POST /payments/signing"] = () =>
      Response.json({
        data: view({
          challenge: {
            ...QR,
            approach: "redirect",
            qrData: null,
            redirectUrl: "https://bank",
          },
        }),
      });
    show(
      <BankIdSigningFlow
        orders={ORDERS}
        signerKnown
        closeButton={null}
        bankName="Handelsbanken"
      />,
    );
    fireEvent.click(button(t.method_qr));
    await screen.findByRole("button", {
      name: t.redirect_continue.replace("{bank}", "Handelsbanken"),
    });
    cleanup();

    show(
      <BankIdSigningFlow
        orders={ORDERS}
        signerKnown
        closeButton={null}
        bankName="Handelsbanken"
        resume={{ batchId: "batch-1", result: "ok", code: null }}
      />,
    );
    expect(
      screen.getByText(t.redirect_waiting.replace("{bank}", "Handelsbanken")),
    ).toBeTruthy();
    expect(screen.queryByRole("img", { name: t.qr_label })).toBeNull();
  });
});
