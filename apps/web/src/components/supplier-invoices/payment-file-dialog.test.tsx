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
import PaymentFileDialog from "@/components/supplier-invoices/PaymentFileDialog";
import sv from "@/messages/sv.json";

/** purchasing.delta.04 (Accounted has no test for this component): what the betalfil dialog asks, says and saves. */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
const downloadFile = vi.hoisted(() => vi.fn());
vi.mock("@/lib/browser/download-file", () => ({ downloadFile }));
vi.mock("@tanstack/react-router", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@tanstack/react-router")>()),
  Link: ({ to, children }: { to: string; children: ReactNode }) => (
    <a href={to}>{children}</a>
  ),
}));

const T = sv.supplier_payment_files;
const LINE = {
  id: "si-1",
  supplier_name: "Derome AB",
  invoice_number: null,
  amount: 1250,
  payment_date: "2026-12-30",
  payee: { type: "bankgiro", label: "BG 123-4567" },
  reference: { type: "ocr", value: "5550001" },
  warnings: [],
  active_batch_id: null,
};
const PREVIEW = {
  format: "pain001",
  eligible: [LINE],
  excluded: [],
  total: 1250,
  debtor_ok: true,
};

const answer = (body: unknown, ok = true) => ({
  ok,
  status: ok ? 200 : 500,
  json: async () => body,
});
const sentBody = (call: number) =>
  JSON.parse(apiFetch.mock.calls[call][1].body as string);

const INVOICE_IDS = ["si-1"];
const onOpenChange = vi.fn();
const onCreated = vi.fn();
function open() {
  render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <PaymentFileDialog
        open
        onOpenChange={onOpenChange}
        invoiceIds={INVOICE_IDS}
        onCreated={onCreated}
      />
    </IntlProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  downloadFile.mockResolvedValue({ ok: true });
});
afterEach(cleanup);

describe("PaymentFileDialog", () => {
  it("says in the dialog why the preview failed, and reads it again on Försök igen", async () => {
    apiFetch.mockResolvedValueOnce(answer({}, false));
    apiFetch.mockResolvedValueOnce(answer({ data: PREVIEW }));
    open();
    await screen.findByText(T.preview_failed_title);
    expect(onOpenChange).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: /försök igen/i }));
    await screen.findByText("Derome AB");
    expect(screen.queryByText(T.preview_failed_title)).toBeNull();
    expect(sentBody(0)).toEqual({ ids: INVOICE_IDS });
  });

  it("names an invoice without a supplier number, and pays the amount typed in Swedish form", async () => {
    apiFetch.mockResolvedValueOnce(answer({ data: PREVIEW }));
    apiFetch.mockResolvedValueOnce(
      answer({
        data: {
          id: "0123abcd-0000-4000-8000-000000000000",
          created_at: "2026-12-23T10:00:00Z",
          format: "bg_lb",
        },
      }),
    );
    open();
    await screen.findByText(sv.supplier_invoices.number_missing);
    fireEvent.change(screen.getByDisplayValue("1250"), {
      target: { value: "1 100,50" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: T.create_and_download }),
    );
    await waitFor(() => expect(onCreated).toHaveBeenCalledTimes(1));
    expect(sentBody(1)).toEqual({
      items: [
        {
          supplier_invoice_id: "si-1",
          amount: 1100.5,
          payment_date: "2026-12-30",
        },
      ],
    });
    expect(downloadFile).toHaveBeenCalledWith(
      expect.objectContaining({
        filename: "betalfil_20261223_0123abcd.txt",
        preferServerFilename: true,
      }),
    );
  });

  it("names the paying account that lacks its IBAN, and says once what to do for the payees the file cannot carry", async () => {
    apiFetch.mockResolvedValueOnce(
      answer({
        data: {
          ...PREVIEW,
          format: "bg_lb",
          debtor_ok: false,
          debtor_missing: "iban",
          debtor_account: {
            cash_account_id: "ca-1",
            name: "Företagskonto",
            ledger_account: "1930",
            iban_last4: null,
          },
          excluded: [
            { id: "si-2", reason: "lb_bank_account_payee" },
            { id: "si-3", reason: "lb_bank_account_payee" },
          ],
        },
      }),
    );
    open();
    await screen.findByText(/Företagskonto \(1930\)/);
    expect(screen.getAllByText(T.lb_bank_account_note)).toHaveLength(1);
    expect(screen.queryByText(T.swedbank_iso2_giro_note)).toBeNull();
    expect(
      screen
        .getByRole("button", { name: T.create_and_download })
        .hasAttribute("disabled"),
    ).toBe(true);
  });
});
