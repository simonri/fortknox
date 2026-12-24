// @vitest-environment jsdom
import { TooltipProvider } from "@fortknox/ui/components/tooltip";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import type { ComponentProps, ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { accountProposal } from "@/lib/bookkeeping/proposal";
import sv from "@/messages/sv.json";
import type { StoredSkattekontoTransaction } from "@/types/skatteverket";
import QuickReviewDialog from "./QuickReviewDialog";
import RotRutPayoutMatchDialog from "./RotRutPayoutMatchDialog";
import SkattekontoInboxCard from "./SkattekontoInboxCard";
import { SuggestionReviewList } from "./SuggestionReviewList";
import type { TransactionWithInvoice } from "./transaction-types";

// banking.delta.05: Accounted only reads these components' source in tests. The cases pin what f55bc8614 added: the
// review shows and hands over the lines the server built from the booking's body, a read-only member meets locked
// controls, and a payout's kontantmetoden share is previewed beside 1513.

const { apiFetch, role, preview, recognition } = vi.hoisted(() => ({
  apiFetch: vi.fn(),
  role: { canWrite: true },
  preview: vi.fn(),
  recognition: vi.fn(),
}));
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
vi.mock("@/lib/hooks/use-can-write", () => ({ useCanWrite: () => role }));
vi.mock("@/lib/hooks/use-proposal-preview", () => ({
  useProposalPreview: preview,
}));
vi.mock("@/components/agent/AgentSheetProvider", () => ({
  useAgentSheet: () => ({
    identity: { avatarId: null, displayName: "Assistent" },
    openAgentSheet: vi.fn(),
  }),
}));
vi.mock("@/lib/navigation/app-router", () => ({
  useAppRouter: () => ({ push: vi.fn() }),
}));
vi.mock("@/lib/invoices/rot-rut-payout-recognition", () => ({
  getPayoutRecognition: recognition,
}));
vi.mock("@/lib/invoices/rot-rut-receivable", () => ({
  getPayoutOreRounding: async () => ({ rounding: 0 }),
}));
vi.mock("@/contexts/CompanyContext", () => {
  const company = { id: "company-1", entity_type: "aktiebolag" };
  return {
    useCompany: () => ({ company }),
    useCompanyOptional: () => ({ company }),
    useAssistantReadsAvailable: () => false,
  };
});

const row = (over: object = {}) =>
  ({
    id: "tx-1",
    date: "2026-05-04",
    description: "Kortköp",
    amount: -1000,
    amount_sek: -1000,
    currency: "SEK",
    exchange_rate: null,
    ...over,
  }) as unknown as TransactionWithInvoice;

function show(ui: ReactNode) {
  return render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
        <TooltipProvider>{ui}</TooltipProvider>
      </IntlProvider>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  role.canWrite = true;
  Element.prototype.scrollIntoView = vi.fn();
  apiFetch.mockImplementation(async () => Response.json({ data: [] }));
  preview.mockImplementation(() => ({
    lines: [],
    loading: false,
    error: null,
  }));
});
afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

describe("QuickReviewDialog", () => {
  const lines = [
    { side: "debet", account: "5420", amount: 1000 },
    { side: "debet", account: "4531", amount: 1000 },
    { side: "kredit", account: "4598", amount: 1000 },
    { side: "kredit", account: "1930", amount: 1000, settlement: true },
  ];
  const proposal = accountProposal({
    id: "account:5420",
    source: "manual",
    label: "Programvaror",
    category: "expense_software",
    account: "5420",
    vat_treatment: "reverse_charge",
    reverse_charge_kind: "non_eu_services",
    amount: -1000,
  });

  function review(
    over: Partial<ComponentProps<typeof QuickReviewDialog>> = {},
  ) {
    const props = {
      onConfirm: vi.fn(async () => null),
      onEditLines: vi.fn(),
      ...over,
    };
    show(
      <QuickReviewDialog
        open
        onOpenChange={vi.fn()}
        transaction={row()}
        proposal={proposal}
        entityType="aktiebolag"
        {...props}
      />,
    );
    return props;
  }

  function editLines() {
    fireEvent.click(
      screen.getByRole("button", { name: sv.common.more_options }),
    );
    return screen.getByRole("button", { name: sv.tx_quick_review.edit_lines });
  }

  it("asks the server for the body it books, and hands over the lines it answers", async () => {
    preview.mockImplementation((request: unknown) => ({
      lines: request ? lines : [],
      loading: false,
      error: null,
    }));
    const { onEditLines } = review();
    expect(preview.mock.calls[0][0]).toMatchObject({
      transaction_id: "tx-1",
      booking: {
        account_override: "5420",
        vat_treatment: "reverse_charge",
        reverse_charge_kind: "non_eu_services",
      },
    });
    expect((await screen.findAllByText(/4531/)).length).toBeGreaterThan(0);
    fireEvent.click(editLines());
    expect(onEditLines).toHaveBeenCalledWith(
      lines,
      expect.objectContaining({ id: "tx-1" }),
    );
  });

  it("says a preview the server refuses, and offers no lines to edit", async () => {
    preview.mockImplementation(() => ({
      lines: [],
      loading: false,
      error: "Förhandsvisningen gick inte",
    }));
    review();
    expect(await screen.findByText("Förhandsvisningen gick inte")).toBeTruthy();
    expect(editLines()).toHaveProperty("disabled", true);
  });
});

describe("a read-only member", () => {
  const skattekontoRow = {
    id: "sk-1",
    transaktionsdatum: "2026-05-04",
    transaktionstext: "Moms",
    belopp_skatteverket: -500,
  } as StoredSkattekontoTransaction;
  const card = () =>
    show(
      <table>
        <tbody>
          <SkattekontoInboxCard
            row={skattekontoRow}
            processing={false}
            selectable
            onBokfor={vi.fn()}
            onMatch={vi.fn()}
            columns={new Set(["date", "category", "amount"])}
          />
        </tbody>
      </table>,
    );
  const pick = () =>
    screen.getByRole("button", { name: sv.tx_skattekonto_card.category_pick });

  it("cannot select or book a skattekonto row", () => {
    card();
    expect(screen.queryAllByRole("checkbox")).toHaveLength(1);
    expect(pick()).toHaveProperty("disabled", false);
    cleanup();
    role.canWrite = false;
    card();
    expect(screen.queryAllByRole("checkbox")).toHaveLength(0);
    expect(pick()).toHaveProperty("disabled", true);
    expect(pick().title).toBe(sv.common.viewer_disabled_tooltip);
  });

  it("cannot confirm a suggested verifikat", () => {
    const list = () =>
      show(
        <SuggestionReviewList
          items={[
            row({
              potential_voucher: {
                id: "je-1",
                voucher_series: "A",
                voucher_number: 7,
                entry_date: "2026-05-04",
              },
            }),
          ]}
          onConfirm={vi.fn()}
          onReject={vi.fn()}
          onOpenMatchVoucher={vi.fn()}
          onRerunMatching={vi.fn()}
          rerunning={false}
        />,
      );
    const confirm = () =>
      screen.getByRole("button", { name: sv.tx_review.confirm });
    list();
    expect(confirm()).toHaveProperty("disabled", false);
    cleanup();
    role.canWrite = false;
    list();
    expect(confirm()).toHaveProperty("disabled", true);
    expect(confirm().title).toBe(sv.common.viewer_disabled_tooltip);
  });
});

describe("RotRutPayoutMatchDialog", () => {
  it("previews the kontantmetoden share as revenue and moms, the rest against 1513", async () => {
    recognition.mockResolvedValue({
      ok: true,
      recognition: {
        amount: 1250,
        lines: [
          { account_number: "3001", debit_amount: 0, credit_amount: 1000 },
          { account_number: "2611", debit_amount: 0, credit_amount: 250 },
        ],
        invoices: [],
      },
    });
    const request = {
      id: "req-1",
      name: "Begäran 1",
      deduction_type: "rot",
      requested_total: 3000,
      decided_total: null,
      status: "submitted",
      invoices: [],
    };
    show(
      <RotRutPayoutMatchDialog
        open
        onOpenChange={vi.fn()}
        transaction={row({
          amount: 3000,
          amount_sek: 3000,
          potential_rot_rut_payout: { requests: [request] },
        })}
        isConfirming={false}
        onConfirm={vi.fn()}
      />,
    );
    expect(
      await screen.findByText(sv.tx_rot_rut_match.booking_recognition_note),
    ).toBeTruthy();
    const text = document.body.textContent?.replace(/\s/g, "") ?? "";
    expect(text).toContain("3001");
    expect(text).toContain("2611");
    await waitFor(() =>
      expect(
        document.body.textContent?.replace(/\s/g, "").includes("1750"),
      ).toBe(true),
    );
  });
});
