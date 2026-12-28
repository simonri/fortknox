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
import { CustomerLossDialog } from "@/components/customer-loss/CustomerLossDialog";
import { CustomerLossNote } from "@/components/customer-loss/CustomerLossNote";
import { RecoveredLossDialog } from "@/components/customer-loss/RecoveredLossDialog";
import { useCustomerLoss } from "@/components/customer-loss/use-customer-loss";
import type { CustomerLossView } from "@/lib/customer-loss/view";
import sv from "@/messages/sv.json";

/**
 * Fortknox-only cases (Accounted had no test that renders the kundförlust dialogs): what each asks before it books, what
 * it sends, and what the invoice page's note says.
 */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
const toast = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast }),
}));
vi.mock("@/lib/reference-data/hooks", () => ({
  usePaymentBankLedger: () => "1930",
  useAccounts: () => ({
    accounts: [{ account_number: "1510", account_name: "Kundfordringar" }],
  }),
}));
vi.mock("@/lib/bookkeeping/use-bas-reference", () => ({
  useBasReference: () => true,
}));

const t = sv.customer_loss;
const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });
const show = (ui: ReactElement) =>
  render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      {ui}
    </IntlProvider>,
  );
const posted = () =>
  apiFetch.mock.calls
    .filter(([path]) => path === "/invoices/inv-1/customer-loss")
    .map(([, init]) => JSON.parse(init.body));

const VIEW: CustomerLossView = {
  enabled: true,
  menuVisible: true,
  invoiceStatus: "overdue",
  accountingMethod: "accrual",
  booked: true,
  remaining: 1250,
  reserve: 0,
  caseOpen: true,
  doubtful: { available: true, reserve: 1000, vat: 250, lines: [] },
  confirmed: {
    available: true,
    amount: 1250,
    net: 1000,
    vat: 250,
    shares: [],
    reserveReleased: 0,
    lines: [
      { account_number: "6351", debit_amount: 1000, credit_amount: 0 },
      { account_number: "2611", debit_amount: 250, credit_amount: 0 },
      { account_number: "1510", debit_amount: 0, credit_amount: 1250 },
    ],
  },
  recovery: null,
  decisions: [],
};

const onDone = vi.fn();
const onOpenChange = vi.fn();
const button = (name: string) =>
  screen.getByRole<HTMLButtonElement>("button", { name });
const type = (label: string, value: string) =>
  fireEvent.change(screen.getByLabelText(label), { target: { value } });

beforeEach(() => {
  apiFetch.mockReset();
  toast.mockReset();
  onDone.mockReset();
  onOpenChange.mockReset();
});
afterEach(cleanup);

describe("CustomerLossDialog", () => {
  const dialog = (view: CustomerLossView = VIEW) => (
    <CustomerLossDialog
      invoiceId="inv-1"
      invoiceNumber="1042"
      view={view}
      providerName="Acme Inkasso"
      today="2026-12-27"
      open
      onOpenChange={onOpenChange}
      onDone={onDone}
    />
  );
  const kind = (label: string) =>
    screen.getByRole("radio", { name: new RegExp(`^${label}`) });

  it("preselects nothing, and books a befarad loss without evidence", async () => {
    apiFetch.mockImplementation(async () => json({ data: {} }));
    show(dialog());
    expect(
      screen
        .getAllByRole("radio")
        .map((radio) => radio.getAttribute("aria-checked")),
    ).toEqual(["false", "false"]);
    expect(button(t.confirm).disabled).toBe(true);
    fireEvent.click(kind(t.kind_doubtful));
    expect(button(t.confirm).disabled).toBe(true);
    type(t.reason, "  Konkurs  ");
    fireEvent.click(button(t.confirm));
    await waitFor(() => expect(onDone).toHaveBeenCalledTimes(1));
    expect(posted()).toEqual([
      { kind: "doubtful", reason: "Konkurs", entry_date: "2026-12-27" },
    ]);
    expect(toast).toHaveBeenCalledWith({ title: t.booked_toast });
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  it("books a konstaterad loss only with its evidence uploaded", async () => {
    apiFetch.mockImplementation(async (path: string) =>
      json({ data: path === "/documents" ? { id: "doc-1" } : {} }),
    );
    show(dialog());
    fireEvent.click(kind(t.kind_confirmed));
    expect(
      screen.getByText(
        t.confirmed_case_open.replace("{provider}", "Acme Inkasso"),
      ),
    ).toBeTruthy();
    type(t.reason, "Konkurs");
    expect(button(t.confirm).disabled).toBe(true);
    fireEvent.change(document.querySelector('input[type="file"]')!, {
      target: {
        files: [new File(["%PDF"], "konkurs.pdf", { type: "application/pdf" })],
      },
    });
    expect(
      await screen.findByText(
        t.evidence_uploaded.replace("{filename}", "konkurs.pdf"),
      ),
    ).toBeTruthy();
    fireEvent.click(button(t.confirm));
    await waitFor(() => expect(posted()).toHaveLength(1));
    expect(posted()[0]).toEqual({
      kind: "confirmed",
      reason: "Konkurs",
      entry_date: "2026-12-27",
      evidence_document_id: "doc-1",
    });
  });

  it("shows the voucher's rows on demand, named from the chart", () => {
    show(dialog());
    fireEvent.click(kind(t.kind_confirmed));
    expect(screen.queryByRole("table")).toBeNull();
    fireEvent.click(button(t.show_voucher));
    const cells = screen
      .getAllByRole("row")
      .slice(1)
      .map((row) =>
        [...row.querySelectorAll("td")].map((td) =>
          (td.textContent ?? "").replace(/\s/g, " "),
        ),
      );
    expect(cells[2]).toEqual(["1510 Kundfordringar", "", "1 250 kr"]);
    expect(cells[0]!.slice(1)).toEqual(["1 000 kr", ""]);
  });

  it("says why a kind is refused and never sends it, and shows the API's refusal", async () => {
    show(
      dialog({
        ...VIEW,
        confirmed: {
          available: false,
          refusal: "CUSTOMER_LOSS_CURRENCY_UNSUPPORTED",
        },
      }),
    );
    fireEvent.click(kind(t.kind_confirmed));
    expect(screen.getByText(t.currency_unsupported)).toBeTruthy();
    expect(screen.queryByLabelText(t.reason)).toBeNull();
    expect(button(t.confirm).disabled).toBe(true);

    apiFetch.mockImplementation(async () =>
      json({ error: { message: "Perioden är låst" } }, 400),
    );
    fireEvent.click(kind(t.kind_doubtful));
    type(t.reason, "Konkurs");
    fireEvent.click(button(t.confirm));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith({
        title: t.failed_toast,
        description: "Perioden är låst",
        variant: "destructive",
      }),
    );
    expect(onDone).not.toHaveBeenCalled();
    expect(onOpenChange).not.toHaveBeenCalled();
  });
});

describe("RecoveredLossDialog", () => {
  it("takes at most what is left, or an amount that closes the claim", async () => {
    apiFetch.mockImplementation(async () => json({ data: {} }));
    show(
      <RecoveredLossDialog
        invoiceId="inv-1"
        invoiceNumber="1042"
        left={1249.6}
        closing={[1250]}
        today="2026-12-27"
        open
        onOpenChange={onOpenChange}
        onDone={onDone}
      />,
    );
    type(t.reason, "Utdelning i konkursen");
    const confirm = button(t.recovery_confirm);
    for (const [amount, disabled] of [
      ["", true],
      ["abc", true],
      ["0", true],
      ["1249,61", true],
      ["1249,60", false],
      ["1250", false],
    ] as const) {
      type(t.recovery_amount, amount);
      expect([amount, confirm.disabled]).toEqual([amount, disabled]);
    }
    type(t.recovery_account, "193");
    expect(confirm.disabled).toBe(true);
    type(t.recovery_account, "1940");
    fireEvent.click(confirm);
    await waitFor(() => expect(onDone).toHaveBeenCalledTimes(1));
    expect(posted()).toEqual([
      {
        kind: "recovered",
        amount: 1250,
        payment_account: "1940",
        reason: "Utdelning i konkursen",
        entry_date: "2026-12-27",
      },
    ]);
  });
});

describe("CustomerLossNote", () => {
  const recovery = {
    available: false,
    left: 0,
    closing: [],
    booked: true,
    caseOpen: true,
  };
  const lines = (view: CustomerLossView | null) => {
    const { container } = show(<CustomerLossNote view={view} />);
    return [...container.querySelectorAll("p")].map((p) => p.textContent);
  };

  it("names a held reserve, a written-off invoice with its recovery, and nothing otherwise", () => {
    expect(lines(null)).toEqual([]);
    expect(lines(VIEW)).toEqual([]);
    expect(lines({ ...VIEW, reserve: 1000 })[0]).toBe(t.doubtful_booked);
    const written = { ...VIEW, reserve: 1000, invoiceStatus: "written_off" };
    expect(lines({ ...written, recovery })).toEqual([
      t.written_off_note,
      t.recovered_note,
      t.recovery_case_open,
    ]);
    expect(
      lines({ ...written, recovery: { ...recovery, booked: false } }),
    ).toEqual([t.written_off_note, t.recovery_not_booked]);
  });
});

describe("useCustomerLoss", () => {
  function Probe({ enabled }: { enabled: boolean }) {
    const { view, refresh } = useCustomerLoss("inv-1", enabled);
    return (
      <button type="button" onClick={() => void refresh()}>
        {view ? view.invoiceStatus : "none"}
      </button>
    );
  }

  it("reads the view once enabled and again on refresh, null when it cannot be read", async () => {
    apiFetch.mockImplementation(async () => json({ data: VIEW }));
    const page = render(<Probe enabled={false} />);
    fireEvent.click(screen.getByRole("button"));
    expect(apiFetch).not.toHaveBeenCalled();
    page.rerender(<Probe enabled />);
    expect(await screen.findByText("overdue")).toBeTruthy();
    expect(apiFetch.mock.calls[0]![0]).toBe("/invoices/inv-1/customer-loss");
    apiFetch.mockImplementation(async () => json({ data: VIEW }, 500));
    fireEvent.click(screen.getByRole("button"));
    expect(await screen.findByText("none")).toBeTruthy();
  });
});
