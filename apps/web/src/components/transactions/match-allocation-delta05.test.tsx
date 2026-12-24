// @vitest-environment jsdom
import { TooltipProvider } from "@fortknox/ui/components/tooltip";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { IntlProvider } from "use-intl";
import {
  afterEach,
  beforeAll,
  beforeEach,
  describe,
  expect,
  it,
  vi,
} from "vitest";
import type { BatchAllocationPrefill } from "@/lib/transactions/parts-read";
import sv from "@/messages/sv.json";
import MatchAllocationDialog from "./MatchAllocationDialog";

// banking.delta.05: Accounted only reads this dialog's source in tests. The cases pin what f55bc8614 added: the picker
// that searches in the database, the pasted list and Skatteverket's beslutsfil, the prefill, the fee and debt rows with
// their voucher preview, and a refusal said in the footer.

const { apiFetch, org } = vi.hoisted(() => ({
  apiFetch: vi.fn(),
  org: { number: "556677-8899" },
}));
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
vi.mock("@/contexts/CompanyContext", () => {
  const company = { id: "company-1", org_number: null };
  return { useCompany: () => ({ company }) };
});
vi.mock("@/lib/reference-data/hooks", () => {
  const accounts = ["1510", "2440", "6570"].map((account_number) => ({
    account_number,
    account_name: account_number,
  }));
  return {
    useAccounts: () => ({ accounts, isLoading: false }),
    useCompanySettings: () => ({
      settings: { org_number: org.number },
      isLoading: false,
    }),
  };
});

const m = sv.tx_match_allocation;
const invoice = (
  id: string,
  number: string,
  remaining: number,
  extra: object = {},
) => ({
  id,
  invoice_number: number,
  status: "sent",
  total: remaining,
  remaining_amount: remaining,
  currency: "SEK",
  exchange_rate: null,
  due_date: "2026-05-30",
  invoice_date: "2026-05-01",
  customer: { name: "Kund AB" },
  ...extra,
});

let open: object[];
let answers: Record<string, () => Response>;
const calls = (path: string) =>
  apiFetch.mock.calls
    .filter(([p]) => (p as string).startsWith(path))
    .map(([p, init]) => ({
      url: p as string,
      body: init?.body && JSON.parse(init.body),
    }));

beforeAll(() => {
  Element.prototype.scrollIntoView = vi.fn();
  Element.prototype.hasPointerCapture = () => false;
});
beforeEach(() => {
  open = [invoice("a", "1001", 1000), invoice("b", "1002", 500)];
  answers = {};
  apiFetch.mockImplementation(async (path: string) => {
    const url = new URL(path, "http://api");
    const key =
      url.pathname + (url.searchParams.has("dry_run") ? "?dry_run" : "");
    if (answers[key]) return answers[key]();
    if (/open-(supplier-)?invoices$/.test(key))
      return Response.json({ data: open });
    return Response.json({ data: [] });
  });
});
afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

function show(
  amount: number,
  initialAllocations: BatchAllocationPrefill[] | null = null,
) {
  const onSuccess = vi.fn();
  render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <TooltipProvider>
        <MatchAllocationDialog
          open
          onOpenChange={vi.fn()}
          transaction={{
            id: "tx-1",
            date: "2026-05-04",
            description: "BG",
            amount,
            currency: "SEK",
          }}
          initialAllocations={initialAllocations}
          onSuccess={onSuccess}
        />
      </TooltipProvider>
    </IntlProvider>,
  );
  return onSuccess;
}

const confirm = () => screen.getByRole("button", { name: m.confirm });
const amountOf = (label: string) =>
  screen.findByLabelText<HTMLInputElement>(
    m.amount_input_aria.replace("{label}", label),
  );
const prefillOf = (...parts: [string, number][]): BatchAllocationPrefill[] =>
  parts.map(([invoice_id, amount]) => ({
    kind: "customer_invoice",
    invoice_id,
    amount,
  }));

describe("the picker", () => {
  it("picks from the list and posts the split once it balances", async () => {
    const onSuccess = show(1500);
    fireEvent.click(await screen.findByRole("option", { name: /1001/ }));
    expect((await amountOf("1001")).value).toBe("1000,00");
    expect(confirm()).toHaveProperty("disabled", true);
    fireEvent.click(screen.getByRole("button", { name: m.add_invoice }));
    fireEvent.click(await screen.findByRole("option", { name: /1002/ }));
    await waitFor(() => expect(confirm()).toHaveProperty("disabled", false));

    fireEvent.click(confirm());

    await waitFor(() => expect(onSuccess).toHaveBeenCalled());
    expect(calls("/transactions/tx-1/match-batch")).toEqual([
      {
        url: "/transactions/tx-1/match-batch",
        body: {
          allocations: [
            { kind: "customer_invoice", invoice_id: "a", amount: 1000 },
            { kind: "customer_invoice", invoice_id: "b", amount: 500 },
          ],
        },
      },
    ]);
  });

  it("sends the search to the database and keeps what is picked", async () => {
    show(1500);
    fireEvent.click(await screen.findByRole("option", { name: /1001/ }));
    fireEvent.click(screen.getByRole("button", { name: m.add_invoice }));
    open = [invoice("old", "77", 500)];
    fireEvent.change(screen.getByRole("combobox"), { target: { value: "77" } });

    expect(await screen.findByRole("option", { name: /77/ })).toBeTruthy();
    expect(calls("/transactions/open-invoices").at(-1)?.url).toContain("q=77");
    expect((await amountOf("1001")).value).toBe("1000,00");
  });

  it("says a failed read, never that there are no open invoices", async () => {
    answers["/transactions/open-invoices"] = () =>
      Response.json({ error: "nere" }, { status: 500 });
    show(1500);

    await screen.findByRole("button", { name: /Försök igen/ });
    expect(screen.queryByText(m.empty_title)).toBeNull();
  });

  it("says a refused confirm in the footer", async () => {
    answers["/transactions/tx-1/match-batch"] = () =>
      Response.json(
        { error: { code: "X", message: "Perioden är låst." } },
        { status: 400 },
      );
    const onSuccess = show(1000, prefillOf(["a", 1000]));
    await amountOf("1001");

    fireEvent.click(confirm());

    expect((await screen.findByRole("alert")).textContent).toContain(
      "Perioden är låst.",
    );
    expect(onSuccess).not.toHaveBeenCalled();
  });
});

describe("the prefill", () => {
  it("picks the suggested invoices, one the list does not hold by id", async () => {
    answers["/transactions/invoices-by-id"] = () =>
      Response.json({ data: [invoice("far", "9", 300)] });
    show(1200, prefillOf(["a", 900], ["far", 300]));

    expect((await amountOf("9")).value).toBe("300,00");
    expect((await amountOf("1001")).value).toBe("900,00");
    expect(calls("/transactions/invoices-by-id").map((c) => c.body)).toEqual([
      { kind: "customer", ids: ["far"] },
    ]);
  });
});

describe("a pasted list", () => {
  it("picks what it names and says why the rest is not picked", async () => {
    answers["/transactions/invoices-for-paste"] = () =>
      Response.json({
        data: { open, closed: [invoice("c", "1003", 0, { status: "paid" })] },
      });
    show(1500);
    fireEvent.click(screen.getByRole("button", { name: m.paste_toggle }));
    fireEvent.change(screen.getByLabelText(m.paste_label), {
      target: { value: "1001\n1002\n1003\n4711" },
    });
    fireEvent.click(screen.getByRole("button", { name: m.paste_apply }));

    expect((await amountOf("1002")).value).toBe("500,00");
    expect(screen.getByText("1003").parentElement?.textContent).toContain(
      m.paste_reason_already_paid,
    );
    expect(screen.getByText("4711").parentElement?.textContent).toContain(
      m.paste_reason_not_found,
    );
    expect(confirm()).toHaveProperty("disabled", false);
  });

  const beslut = (utforare: string) =>
    new File(
      [
        JSON.stringify({
          version: "1",
          utforare,
          beslut: [
            {
              namn: "MAJ",
              referensnummer: "12345678901",
              arenden: [
                {
                  personnummer: "199001011234",
                  fakturanummer: "1001",
                  godkantBelopp: 700,
                },
              ],
            },
          ],
        }),
      ],
      "beslut.json",
    );
  async function upload(file: File) {
    fireEvent.click(screen.getByRole("button", { name: m.paste_toggle }));
    fireEvent.change(document.querySelector('input[type="file"]')!, {
      target: { files: [file] },
    });
  }

  it("reads a beslutsfil at the approved amounts and never sends the personnummer", async () => {
    answers["/transactions/invoices-for-paste"] = () =>
      Response.json({ data: { open, closed: [] } });
    show(700);
    await upload(beslut("165566778899"));

    expect((await amountOf("1001")).value).toBe("700,00");
    expect(JSON.stringify(apiFetch.mock.calls)).not.toContain("199001011234");
  });

  it("refuses another utförare's file", async () => {
    show(700);
    await upload(beslut("165020000013"));

    expect(await screen.findByText(m.paste_beslut_wrong_company)).toBeTruthy();
    expect(calls("/transactions/invoices-for-paste")).toEqual([]);
  });
});

describe("fee and debt rows", () => {
  const LINES = [
    {
      account_number: "1930",
      debit_amount: 970,
      credit_amount: 0,
      line_description: "Bank",
    },
  ];

  it("books a payout's gap as a fee, with the route's dry run shown before the confirm", async () => {
    answers["/transactions/tx-1/match-batch?dry_run"] = () =>
      Response.json({ data: { expected_lines: LINES } });
    show(970, prefillOf(["a", 970]));
    await amountOf("1001");

    fireEvent.click(screen.getByRole("button", { name: m.fee_add }));

    expect((await amountOf("1001")).value).toBe("1000,00");
    await screen.findByRole("table");
    const [dryRun] = calls("/transactions/tx-1/match-batch");
    expect(dryRun.url).toBe("/transactions/tx-1/match-batch?dry_run=true");
    expect(dryRun.body).toEqual({
      allocations: [
        { kind: "customer_invoice", invoice_id: "a", amount: 1000 },
      ],
      fees: [{ account: "6570", amount: 30 }],
    });
  });

  it("books an incoming rest on the customer receivable from before", async () => {
    show(1200, prefillOf(["a", 900]));
    await amountOf("1001");
    fireEvent.click(
      screen.getByRole("button", {
        name: m.remainder_as_customer_receivable.replace("{account}", "1510"),
      }),
    );
    await waitFor(() => expect(confirm()).toHaveProperty("disabled", false));

    fireEvent.click(confirm());

    await waitFor(() =>
      expect(
        calls("/transactions/tx-1/match-batch").find(
          (c) => !c.url.includes("dry_run"),
        )?.body,
      ).toEqual({
        allocations: [
          { kind: "customer_invoice", invoice_id: "a", amount: 1000 },
        ],
        customer_receivables: [{ account: "1510", amount: 200 }],
      }),
    );
  });
});
