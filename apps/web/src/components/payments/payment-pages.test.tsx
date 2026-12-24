// @vitest-environment jsdom
import { TooltipProvider } from "@fortknox/ui/components/tooltip";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import type { ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { formatSigningLinkExpiry } from "@/lib/payments/orders/signing-link-expiry";
import sv from "@/messages/sv.json";
import { PayeeChangeDialog } from "./PayeeChangeDialog";
import { PaymentOrdersPage } from "./PaymentOrdersPage";
import { PaymentSigningLinkPage } from "./PaymentSigningLinkPage";
import type { PaymentOrder } from "./payments-client";
import { SupplierPayeeAlertLine } from "./SupplierPayeeAlertLine";
import {
  recallSigningLinkPersonalNumber,
  type SigningLinkPageData,
} from "./signing-links-client";
import {
  type VerificationStateLike,
  VerificationStateText,
} from "./VerificationStateText";

/**
 * Fortknox-only cases (banking.web.10 and .11; Accounted tests none of these files beyond the source pins of
 * use-bulk-selection.test.ts): Betalningar, the page behind a payment signing link and the decision on changed supplier
 * bank details with the invoice page's line about them, against the API paths and bodies they send, and the
 * verification sentences.
 */

const toastMock = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast: toastMock }),
}));
const access = vi.hoisted(() => ({ canWrite: true }));
vi.mock("@/lib/hooks/use-can-write", () => ({
  useCanWrite: () => access,
}));
vi.mock("@/lib/navigation/use-search-params", async () => {
  const { useMemo } = await import("react");
  return {
    useSearchParams: () => {
      const search = window.location.search;
      return useMemo(() => new URLSearchParams(search), [search]);
    },
    usePathname: () => "/payments",
  };
});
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

/** The first poll comes a second after the flow resumes. */
const POLL_WAIT = { timeout: 3000 };

const t = sv.payments_page;
const tl = sv.payment_signing_page;
const tp = sv.supplier_payee_change;
const tb = sv.bank_payments;

function show(node: ReactNode) {
  return render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <TooltipProvider>{node}</TooltipProvider>
    </IntlProvider>,
  );
}
const data = (value: unknown) => () => Response.json({ data: value });
const refused = (code: string, status: number) => () =>
  Response.json({ error: { code, message: code } }, { status });
const posts = (path: string) =>
  calls.filter((c) => c.method === "POST" && c.path === path);

const account = (id: string) => ({
  id,
  name: `Konto ${id}`,
  ledger_account: id === "savings" ? "1931" : "1930",
  iban: "SE4550000000058398257466",
  bank_name: "SEB",
  payable: true,
  reason: null,
  account_context: "corporate",
  is_primary: id === "checking",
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

function order(id: string, over: Partial<PaymentOrder> = {}): PaymentOrder {
  return {
    id,
    supplier_invoice_id: `inv-${id}`,
    cash_account_id: "checking",
    batch_id: null,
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
    reference: `ref-${id}`,
    supplier_invoice: null,
    ...over,
  } as PaymentOrder;
}

beforeEach(() => {
  calls = [];
  access.canWrite = true;
  toastMock.mockReset();
  window.history.replaceState(null, "", "/payments");
  window.sessionStorage.clear();
  answers = {
    "GET /payments/availability": data(availability()),
    "GET /payments/orders": data([]),
    "GET /payments/signing-links": data([]),
    "GET /supplier-invoices/payee-alerts": data([]),
  };
});
afterEach(cleanup);

describe("Betalningar", () => {
  const list = (orders: PaymentOrder[]) => {
    answers["GET /payments/orders"] = data(orders);
  };
  const row = async (id: string) =>
    (await screen.findByText(`ref-${id}`)).closest("tr") as HTMLElement;
  /** The row's action, from its own column (below sm the same one folds under the label). */
  const action = async (id: string, name: string) =>
    within(await row(id)).getAllByRole("button", { name })[0] as HTMLElement;

  it("groups the orders by where they stand", async () => {
    list([
      order("a"),
      order("b", { status: "approved" }),
      order("c", { status: "rejected", provider_error_code: "XYZ" }),
    ]);
    show(<PaymentOrdersPage />);
    await row("a");
    const heads = screen
      .getAllByRole("heading", { level: 2 })
      .map((h) => h.textContent);
    expect(heads).toEqual([
      `${t.section_to_approve} (1)`,
      `${t.section_to_sign} (1)`,
      `${t.section_closed} (1)`,
      t.files_heading,
    ]);
    expect(within(await row("c")).getAllByText("XYZ").length).toBeGreaterThan(
      0,
    );
  });

  it("marks only a waiting payment whose bank details nobody approved", async () => {
    answers["GET /supplier-invoices/payee-alerts"] = data([
      {
        supplier_invoice_id: "inv-a",
        alert: "changed",
        hold: "payee_unconfirmed",
      },
      { supplier_invoice_id: "inv-b", alert: "changed", hold: null },
    ]);
    list([order("a"), order("b")]);
    show(<PaymentOrdersPage />);
    const held = await row("a");
    await waitFor(() =>
      expect(
        within(held).getAllByText(tb.payee_alert_badge).length,
      ).toBeGreaterThan(0),
    );
    expect(within(await row("b")).queryByText(tb.payee_alert_badge)).toBeNull();
  });

  it("signs only orders of one account together", async () => {
    list([
      order("a", { status: "approved" }),
      order("b", { status: "approved" }),
      order("c", { status: "approved", cash_account_id: "savings" }),
    ]);
    show(<PaymentOrdersPage />);
    fireEvent.click(await row("a"));
    expect(await screen.findByText(t.mixed_accounts_hint)).toBeTruthy();
    fireEvent.click(await row("c"));
    fireEvent.click(screen.getByRole("button", { name: "Välj alla (2)" }));
    fireEvent.click(
      await screen.findByRole("button", { name: "Signera 2 betalningar" }),
    );
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText(/^2 betalningar om totalt/)).toBeTruthy();
  });

  it("takes an approval back and reads the list again", async () => {
    list([order("a", { status: "approved" })]);
    answers["POST /payments/orders/unapprove"] = data({ unapproved: ["a"] });
    show(<PaymentOrdersPage />);
    fireEvent.click(await action("a", t.unapprove));
    await waitFor(() =>
      expect(
        calls.filter((c) => c.path === "/payments/orders").length,
      ).toBeGreaterThan(1),
    );
    expect(posts("/payments/orders/unapprove")[0]?.body).toEqual({
      order_ids: ["a"],
    });
  });

  it("offers to release a payment the bank holds unsigned and will not cancel", async () => {
    list([order("a", { status: "awaiting_signature", batch_id: "batch-1" })]);
    let released = false;
    answers["POST /payments/orders/a/cancel"] = (body) => {
      if (body?.release_unsigned) {
        released = true;
        return Response.json({
          data: { cancelled: true, status: "cancelled" },
        });
      }
      return Response.json(
        {
          error: {
            code: "PAYMENT_CANCEL_UNSIGNED_REFUSED",
            message: "Nej",
            details: { releasable: true },
          },
        },
        { status: 409 },
      );
    };
    show(<PaymentOrdersPage />);
    fireEvent.click(await action("a", t.cancel_one));
    fireEvent.click(
      await screen.findByRole("button", { name: t.cancel_confirm }),
    );
    fireEvent.click(
      await screen.findByRole("button", { name: t.release_unsigned_confirm }),
    );
    await waitFor(() => expect(released).toBe(true));
    await waitFor(() =>
      expect(toastMock).toHaveBeenCalledWith(
        expect.objectContaining({ title: t.release_unsigned_done_title }),
      ),
    );
  });

  it("settles a payment the bank never answered for against the booked one", async () => {
    list([
      order("a", {
        status: "submitted",
        outcome_unknown_at: "2026-12-20T10:00:00Z",
      }),
    ]);
    answers["GET /supplier-invoices/inv-a"] = data({
      payments: [
        {
          id: "pay-1",
          payment_date: "2026-12-20",
          amount: 100,
          currency: "SEK",
        },
      ],
    });
    answers["POST /payments/orders/a/resolve"] = data({ status: "paid" });
    show(<PaymentOrdersPage />);
    fireEvent.click(await action("a", t.resolve));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getAllByRole("radio")[1] as HTMLElement);
    const confirm = within(dialog).getByRole("button", {
      name: tb.resolve_confirm,
    }) as HTMLButtonElement;
    await waitFor(() => expect(confirm.disabled).toBe(false));
    fireEvent.click(confirm);
    await waitFor(() =>
      expect(posts("/payments/orders/a/resolve")[0]?.body).toEqual({
        resolution: "paid",
        supplier_invoice_payment_id: "pay-1",
      }),
    );
  });

  it("reopens the signing a return from the bank's page names, once, and drops the parameters", async () => {
    window.history.replaceState(
      null,
      "",
      "/payments?signing=7d0f4f4e-7a35-4a5e-8f57-0d3f6a0c9b11&result=ok",
    );
    const batch = "7d0f4f4e-7a35-4a5e-8f57-0d3f6a0c9b11";
    list([order("a", { status: "awaiting_signature", batch_id: batch })]);
    show(<PaymentOrdersPage />);
    await screen.findByRole("dialog");
    await waitFor(
      () =>
        expect(
          calls.some((c) => c.method === "POST" && c.path.includes(batch)),
        ).toBe(true),
      POLL_WAIT,
    );
    expect(window.location.search).toBe("");
  });

  it("does not call bank payments off when the reads failed", async () => {
    answers["GET /payments/availability"] = refused("INTERNAL", 500);
    answers["GET /payments/orders"] = refused("INTERNAL", 500);
    show(<PaymentOrdersPage />);
    expect(await screen.findByText(t.load_failed_title)).toBeTruthy();
    expect(screen.queryByText(t.not_available)).toBeNull();
  });

  it("points at the payment files when bank payments are not open", async () => {
    answers["GET /payments/availability"] = data(
      availability({ available: false, accounts: [] }),
    );
    show(<PaymentOrdersPage />);
    expect(await screen.findByText(t.not_available)).toBeTruthy();
    expect(
      screen.getByRole("link", { name: t.files_link }).getAttribute("href"),
    ).toBe("/supplier-invoices/payment-files");
  });

  it("gives a reader the list and no actions", async () => {
    access.canWrite = false;
    list([order("a"), order("b", { status: "approved" })]);
    show(<PaymentOrdersPage />);
    expect(within(await row("a")).queryAllByRole("button")).toEqual([]);
    expect(within(await row("b")).queryAllByRole("button")).toEqual([]);
  });
});

describe("the payment signing link", () => {
  const TOKEN = "tok-12345678";
  const link = (
    over: Partial<SigningLinkPageData> = {},
  ): SigningLinkPageData => ({
    state: "ready",
    company_name: "Testbolaget AB",
    requester: "Anna",
    note: "Hyran",
    expires_at: "2026-12-26T13:05:00Z",
    bank_name: "SEB",
    account: { name: "Företagskonto", iban: "SE45" },
    order_count: 1,
    total_amount: 250,
    currency: "SEK",
    orders: [
      {
        payment_order_id: "o-1",
        payee_name: "Elbolaget",
        payee_label: "BG 5050-1055",
        amount: 250,
        currency: "SEK",
        requested_execution_date: "2026-12-28",
        reference_type: "ocr",
        reference: "4400112233",
        status: "approved",
      },
    ],
    signing: null,
    ...over,
  });
  const page = (over?: Partial<SigningLinkPageData>) =>
    show(<PaymentSigningLinkPage token={TOKEN} initial={link(over)} />);

  it("shows the basket, the note and when the link runs out", () => {
    const { container } = page();
    expect(screen.getByText("Elbolaget")).toBeTruthy();
    expect(screen.getByText("Hyran")).toBeTruthy();
    expect(container.textContent).toContain("OCR 4400112233");
    expect(container.textContent).toContain(
      "Länken gäller till 26 december 2026 kl. 14:05.",
    );
  });

  it("starts the signing on the link's own route with the typed personnummer", async () => {
    page();
    fireEvent.change(screen.getByLabelText(tb.personal_number_label), {
      target: { value: "199001012385" },
    });
    fireEvent.click(screen.getByRole("button", { name: tb.method_qr }));
    await waitFor(() =>
      expect(posts(`/betala/${TOKEN}/signing`)[0]?.body).toMatchObject({
        method: "qr",
        personal_number: "199001012385",
      }),
    );
    expect(recallSigningLinkPersonalNumber(TOKEN)).toBe("199001012385");
  });

  it("asks for the number again before it polls a signing that waits at the bank", async () => {
    page({
      state: "in_signing",
      signing: { batch_id: "batch-1", status: "awaiting_signature" },
    });
    expect(screen.getByText(tl.resume_intro)).toBeTruthy();
    expect(calls).toEqual([]);
    fireEvent.change(screen.getByLabelText(tl.personal_number_label), {
      target: { value: "199001012385" },
    });
    fireEvent.click(screen.getByRole("button", { name: tl.resume_continue }));
    await waitFor(
      () =>
        expect(
          posts(`/betala/${TOKEN}/signing/batch-1/poll`)[0]?.body,
        ).toMatchObject({ personal_number: "199001012385" }),
      POLL_WAIT,
    );
  });

  it("offers nothing to sign when the payments changed or are done", () => {
    page({ state: "changed" });
    expect(screen.getByText(tl.changed_title)).toBeTruthy();
    expect(screen.queryByRole("button")).toBeNull();
    cleanup();
    page({
      state: "done",
      signing: { batch_id: "batch-1", status: "awaiting_second_signer" },
      second_signature_here: true,
    });
    expect(
      screen.getByText(/^Betalningarna ligger hos banken .* Anna kan be/),
    ).toBeTruthy();
    expect(screen.queryByText("Elbolaget")).toBeNull();
  });

  it("writes the expiry in Stockholm time", () => {
    expect(formatSigningLinkExpiry("2026-10-17T12:05:00Z")).toBe(
      "17 oktober 2026 kl. 14:05",
    );
    expect(formatSigningLinkExpiry("2026-10-17T22:30:00Z")).toBe(
      "18 oktober 2026 kl. 00:30",
    );
  });
});

describe("changed supplier bank details", () => {
  const PATH = "/supplier-invoices/inv-1/payee";
  const view = (over: object = {}) => ({
    supplier_invoice_id: "inv-1",
    supplier_id: "sup-1",
    supplier_name: "Elbolaget",
    kind: "changed",
    alert: "changed",
    decision: null,
    hold: "payee_unconfirmed",
    old_payee: "BG 5050-1055",
    new_payee: "BG 991-2346",
    new_payee_key: "bankgiro:9912346",
    last_decision: null,
    payable: true,
    ...over,
  });
  function dialog() {
    const onDecided = vi.fn();
    const onOpenChange = vi.fn();
    show(
      <PayeeChangeDialog
        supplierInvoiceId="inv-1"
        onOpenChange={onOpenChange}
        onDecided={onDecided}
      />,
    );
    return { onDecided, onOpenChange };
  }

  it("approves with the supplier card updated and the note trimmed", async () => {
    answers[`GET ${PATH}`] = data(view());
    answers[`POST ${PATH}`] = data({
      decision: "confirmed",
      supplier_card_updated: true,
    });
    const { onDecided, onOpenChange } = dialog();
    await screen.findByText("BG 991-2346");
    fireEvent.change(screen.getByLabelText(tp.note_label), {
      target: { value: " ringde " },
    });
    fireEvent.click(screen.getByRole("button", { name: tp.confirm }));
    await waitFor(() => expect(onDecided).toHaveBeenCalledWith("confirmed"));
    expect(posts(PATH)[0]?.body).toEqual({
      decision: "confirmed",
      update_supplier_card: true,
      note: "ringde",
    });
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  it("rejects without touching the card, and cannot reject twice", async () => {
    answers[`GET ${PATH}`] = data(view());
    answers[`POST ${PATH}`] = data({
      decision: "rejected",
      supplier_card_updated: false,
    });
    const { onDecided } = dialog();
    await screen.findByText("BG 991-2346");
    fireEvent.click(screen.getByRole("button", { name: tp.reject }));
    await waitFor(() => expect(onDecided).toHaveBeenCalledWith("rejected"));
    expect(posts(PATH)[0]?.body).toEqual({ decision: "rejected" });
    cleanup();
    answers[`GET ${PATH}`] = data(view({ decision: "rejected" }));
    dialog();
    await screen.findByText(tp.rejected_before);
    expect(
      (screen.getByRole("button", { name: tp.reject }) as HTMLButtonElement)
        .disabled,
    ).toBe(true);
  });

  it("says when Bankgirot has another name on the account", async () => {
    answers[`GET ${PATH}`] = data(view());
    answers["GET /payments/creditor-lookup?giro=9912346&type=bankgiro"] = data({
      enabled: true,
      available: true,
      creditor_name: "Bluffbolaget",
    });
    dialog();
    expect(
      await screen.findByText(
        "Bankgirot har Bluffbolaget registrerat på kontot, inte Elbolaget.",
      ),
    ).toBeTruthy();
  });

  it("stays open when the decision could not be saved", async () => {
    answers[`GET ${PATH}`] = data(view());
    answers[`POST ${PATH}`] = refused("INTERNAL", 500);
    const { onDecided, onOpenChange } = dialog();
    await screen.findByText("BG 991-2346");
    fireEvent.click(screen.getByRole("button", { name: tp.confirm }));
    await waitFor(() =>
      expect(toastMock).toHaveBeenCalledWith(
        expect.objectContaining({
          title: tp.decide_failed_title,
          variant: "destructive",
        }),
      ),
    );
    expect(onDecided).not.toHaveBeenCalled();
    expect(onOpenChange).not.toHaveBeenCalled();
  });

  describe("the line on the supplier invoice page", () => {
    const line = () =>
      show(<SupplierPayeeAlertLine supplierInvoiceId="inv-1" />);
    const read = async () => {
      await waitFor(() => expect(calls.length).toBeGreaterThan(0));
      await new Promise((resolve) => setTimeout(resolve, 0));
    };

    it("names the account on the invoice and the one on the card", async () => {
      answers[`GET ${PATH}`] = data(view());
      line();
      await screen.findByText(
        "Fakturan anger BG 991-2346, men leverantörskortet har BG 5050-1055. Betalningen är spärrad tills någon har godkänt de nya uppgifterna.",
      );
    });

    it("says when the card has no bank details, and when they were rejected", async () => {
      answers[`GET ${PATH}`] = data(
        view({ alert: "new_supplier_account", old_payee: null }),
      );
      line();
      await screen.findByText(/men leverantörskortet saknar bankuppgifter/);
      cleanup();
      answers[`GET ${PATH}`] = data(
        view({
          alert: "new_supplier_account",
          hold: "payee_rejected",
          decision: "rejected",
        }),
      );
      line();
      await screen.findByText(
        /^Bankuppgifterna BG 991-2346 på fakturan nekades\./,
      );
    });

    it.each([
      ["nothing holds the payment", data(view({ hold: null }))],
      ["the invoice is paid or credited", data(view({ payable: false }))],
      ["the read failed", refused("INTERNAL", 500)],
    ])("shows nothing when %s", async (_when, answer) => {
      answers[`GET ${PATH}`] = answer;
      const { container } = line();
      await read();
      expect(container.textContent).toBe("");
    });

    it("gives a reader the sentence without Granska", async () => {
      access.canWrite = false;
      answers[`GET ${PATH}`] = data(view());
      line();
      await screen.findByText(/^Fakturan anger BG 991-2346/);
      expect(screen.queryByText(tp.review)).toBeNull();
    });

    it("opens the decision on what it read and goes away once it is approved", async () => {
      answers[`GET ${PATH}`] = data(view());
      answers[`POST ${PATH}`] = () => {
        answers[`GET ${PATH}`] = data(view({ hold: null }));
        return Response.json({
          data: { decision: "confirmed", supplier_card_updated: true },
        });
      };
      line();
      fireEvent.click(await screen.findByText(tp.review));
      const confirm = await screen.findByRole("button", { name: tp.confirm });
      expect(calls.filter((c) => c.path === PATH)).toHaveLength(1);
      fireEvent.click(confirm);
      await waitFor(() =>
        expect(screen.queryByText(/^Fakturan anger/)).toBeNull(),
      );
      expect(posts(PATH)).toHaveLength(1);
      expect(
        calls.filter((c) => c.path === PATH && c.method === "GET"),
      ).toHaveLength(2);
    });
  });
});

describe("the verification sentence", () => {
  const until = "2026-12-24T15:30:00";
  it.each<[Partial<VerificationStateLike>, string]>([
    [{ state: "not_started" }, sv.payments_verification.state_not_started],
    [
      { state: "form_open", link_expires_at: until },
      "Formuläret är öppet, länken gäller till 2026-12-24 15:30. Statusen uppdateras här när det är signerat.",
    ],
    [
      { state: "awaiting_signatory", link_expires_at: until },
      "Formuläret är hos den som ska signera, länken gäller till 2026-12-24 15:30. Statusen uppdateras här när det är signerat.",
    ],
    [{ state: "link_expired" }, sv.payments_verification.state_link_expired],
    [
      { state: "valid", valid_until: "2027-06-22" },
      "Verifierat för betalningar till 22 juni 2027.",
    ],
    [{ state: "valid" }, "Verifierat för betalningar."],
    [
      { state: "expiring", valid_until: "2027-01-10" },
      "Verifierat till 10 jan. 2027: förnya innan dess så att betalningarna inte stoppas.",
    ],
    [
      { state: "expired", valid_until: "2026-12-01" },
      "Verifieringen gick ut 1 dec. 2026. Förnya den för att betala via banken.",
    ],
    [
      { state: "expired" },
      "Verifieringen har gått ut. Förnya den för att betala via banken.",
    ],
  ])("says where %o stands", (verification, sentence) => {
    const { container } = show(
      <VerificationStateText
        verification={{
          state: "not_started",
          valid_until: null,
          link_expires_at: null,
          ...verification,
        }}
      />,
    );
    expect(container.textContent).toBe(sentence);
  });
});
