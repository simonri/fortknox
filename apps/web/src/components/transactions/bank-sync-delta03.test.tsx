// @vitest-environment jsdom
import {
  act,
  cleanup,
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
} from "@testing-library/react";
import type { ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import sv from "@/messages/sv.json";

// banking.delta.03: neither component nor hook has an Accounted test. These cases pin what f55bc8614 changed: an
// Open Payments row syncs, renews and finishes through its own routes, an Enable Banking renewal goes where the switch
// campaign sends it, an unfinished read is said as such, the chip never calls a connection nothing fetches stale, and
// the assistant's pick carries its moms and its reverse-charge box.

const { toast, push, apiFetch, sync, closed, conns, status, canAsk } =
  vi.hoisted(() => ({
    toast: vi.fn(),
    push: vi.fn(),
    apiFetch: vi.fn(),
    sync: vi.fn(),
    closed: vi.fn(),
    conns: vi.fn(),
    status: vi.fn(),
    canAsk: { value: true },
  }));
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast }),
}));
vi.mock("@/lib/navigation/app-router", () => ({
  useAppRouter: () => ({ push, refresh: vi.fn() }),
}));
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
vi.mock("@/components/bank-feed/open-payments-client", async (original) => ({
  ...(await original<
    typeof import("@/components/bank-feed/open-payments-client")
  >()),
  syncOpenPaymentsConnection: sync,
}));
vi.mock("@/components/bank-feed/closed-renewal", () => ({
  closedRenewalDestination: closed,
}));
vi.mock("@/lib/transactions/page-reads", () => ({
  fetchBankSyncConnections: conns,
  fetchBankConnectionStatus: status,
}));
const company = { id: "co-1" };
vi.mock("@/contexts/CompanyContext", () => ({
  useCompany: () => ({ company }),
  useCapability: () => true,
  useAssistantReadsAvailable: () => canAsk.value,
}));
vi.mock("@/lib/reference-data/invalidate", () => ({
  invalidateReferenceData: vi.fn(),
}));
vi.mock("@/components/agent/AgentSheetProvider", () => ({
  useAgentSheet: () => ({ identity: { avatarId: null } }),
}));
vi.mock("@/components/agent/AgentAvatar", () => ({ default: () => null }));
vi.mock("@/components/auth/HrefLink", () => ({
  Link: ({ href, children }: { href: string; children: ReactNode }) => (
    <a href={href}>{children}</a>
  ),
}));

import { OpenPaymentsClientError } from "@/components/bank-feed/open-payments-client";
import type { AssistantRead } from "@/lib/agent/categorize/read-shape";
import {
  type BankConn,
  resetBankSyncStore,
} from "@/lib/transactions/bank-sync-store";
import AiCategorizeProposal, { pickFromRead } from "./AiCategorizeProposal";
import { useBankSync } from "./BankSyncNowButton";
import BankSyncStatusChip from "./BankSyncStatusChip";

function wrapper({ children }: { children: ReactNode }) {
  return (
    <IntlProvider locale="sv" messages={sv}>
      {children}
    </IntlProvider>
  );
}

function answer(body: unknown, ok = 200) {
  return new Response(JSON.stringify(body), { status: ok });
}

function conn(over: Partial<BankConn> = {}): BankConn {
  return {
    id: "c-1",
    bank_name: "Swedbank",
    status: "active",
    provider: "enable-banking-se",
    last_synced_at: null,
    aggregator: "enable_banking",
    ...over,
  };
}

beforeEach(() => {
  vi.clearAllMocks();
  resetBankSyncStore();
  canAsk.value = true;
  conns.mockResolvedValue({ data: [], error: null });
  closed.mockResolvedValue(null);
});
afterEach(cleanup);

async function run(c: BankConn) {
  const { result } = renderHook(() => useBankSync(), { wrapper });
  await act(async () => {
    await result.current.runFor(c);
  });
}

describe("useBankSync", () => {
  it("syncs an Open Payments row through its own route and counts what came in", async () => {
    sync.mockResolvedValue({ imported: 1, duplicates: 2 });
    await run(conn({ aggregator: "open_payments" }));
    expect(sync).toHaveBeenCalledWith("c-1");
    expect(apiFetch).not.toHaveBeenCalled();
    expect(toast.mock.calls[0][0].description).toBe(
      `${sv.transactions.bank_sync_new_since_last_visit_one}. ${sv.transactions.bank_sync_duplicates_skipped_many.replace("{count}", "2")}`,
    );
  });

  it("says a read the bank holds back calmly, and any other failure as an error", async () => {
    sync.mockRejectedValue(
      new OpenPaymentsClientError(
        { error: { code: "BANK_SYNC_COOLDOWN", message: "Vänta" } },
        429,
      ),
    );
    await run(conn({ aggregator: "open_payments" }));
    expect(toast.mock.calls[0][0].variant).toBeUndefined();
    sync.mockRejectedValue(new OpenPaymentsClientError({ error: {} }, 500));
    await run(conn({ aggregator: "open_payments" }));
    expect(toast.mock.calls[1][0].variant).toBe("destructive");
  });

  it("tries a failed Open Payments read again, and renews or finishes the row in Koppla banken", async () => {
    sync.mockResolvedValue({ imported: 0, duplicates: 0 });
    await run(conn({ aggregator: "open_payments", status: "error" }));
    expect(sync).toHaveBeenCalledTimes(1);
    await run(conn({ aggregator: "open_payments", status: "expired" }));
    expect(push).toHaveBeenLastCalledWith(
      "/settings/banking?bank_connect=c-1&renew=1",
    );
    await run(
      conn({ aggregator: "open_payments", status: "pending_selection" }),
    );
    expect(push).toHaveBeenLastCalledWith("/settings/banking?bank_connect=c-1");
    expect(apiFetch).not.toHaveBeenCalled();
  });

  it("sends an Enable Banking renewal where the switch campaign does, and renews when it cannot be read", async () => {
    closed.mockResolvedValueOnce("/import?mode=bank");
    await run(conn({ status: "expired" }));
    expect(push).toHaveBeenCalledWith("/import?mode=bank");
    expect(apiFetch).not.toHaveBeenCalled();
    closed.mockRejectedValueOnce(new Error("Unavailable"));
    apiFetch.mockResolvedValue(answer({ error: "Nej" }, 500));
    await run(conn({ status: "expired" }));
    expect(apiFetch.mock.calls[0][0]).toBe(
      "/extensions/ext/enable-banking/connect",
    );
  });

  it("says a read the bank had not finished as such", async () => {
    apiFetch.mockResolvedValue(answer({ imported: 1, incomplete: true }));
    await run(conn());
    expect(toast.mock.calls[0][0].description).toBe(
      `${sv.transactions.bank_sync_new_since_last_visit_one}. ${sv.transactions.bank_sync_incomplete}`,
    );
  });
});

describe("BankSyncStatusChip", () => {
  const row = {
    id: "c-1",
    status: "active",
    last_synced_at: "2026-01-01T00:00:00Z",
    consent_expires: null,
    aggregator: "open_payments",
    accounts_data: [{ enabled: true }],
  };

  it("warns about a connection that stopped, never about one with nothing to fetch", async () => {
    status.mockResolvedValue({ data: [row], error: null });
    render(<BankSyncStatusChip />, { wrapper });
    expect(
      await screen.findByText(sv.transactions.bank_sync_stale_warning, {
        exact: false,
      }),
    ).toBeDefined();
    cleanup();
    status.mockResolvedValue({
      data: [{ ...row, accounts_data: [{ enabled: false }] }],
      error: null,
    });
    render(<BankSyncStatusChip />, { wrapper });
    await waitFor(() => expect(status).toHaveBeenCalledTimes(2));
    expect(
      screen.queryByText(sv.transactions.bank_sync_stale_warning, {
        exact: false,
      }),
    ).toBeNull();
  });

  it("links a waiting Open Payments row to Koppla banken", async () => {
    status.mockResolvedValue({
      data: [{ ...row, status: "pending_selection" }],
      error: null,
    });
    render(<BankSyncStatusChip />, { wrapper });
    expect((await screen.findByRole("link")).getAttribute("href")).toBe(
      "/settings/banking?bank_connect=c-1",
    );
  });
});

function assistantRead(over: Partial<AssistantRead> = {}): AssistantRead {
  return {
    transaction_id: "tx-1",
    underlag_key: null,
    has_underlag: false,
    account: "6540",
    category: null,
    vat_treatment: "reverse_charge",
    reverse_charge: true,
    reverse_charge_kind: "non_eu_services",
    confidence: 0.9,
    model_confidence: "high",
    agreement: 1,
    from_candidate: false,
    reasoning: "Molntjänst.",
    candidates: [],
    model: null,
    ...over,
  };
}

describe("AiCategorizeProposal", () => {
  it("keeps a candidate's unknown moms apart from none", () => {
    const candidate = {
      account: "6540",
      label: "IT-tjänster",
      vatTreatment: null,
      source: "counterparty_template" as const,
      confidence: 0.9,
    };
    const read = assistantRead({ vat_treatment: null, from_candidate: true });
    expect(
      pickFromRead({
        ...read,
        candidates: [{ ...candidate, vatUnknown: true }],
      }),
    ).toMatchObject({ vat: "standard_25", vatUnknown: true });
    const known = pickFromRead({ ...read, candidates: [candidate] });
    expect(known?.vat).toBe("none");
    expect(known).not.toHaveProperty("vatUnknown");
  });

  it("does not call the same account in another reverse-charge box agreement", () => {
    const show = (box: "eu_services" | "non_eu_services") =>
      render(
        <AiCategorizeProposal
          transactionId="tx-1"
          open
          currentAccount="6540"
          currentBox={box}
          onTake={vi.fn()}
          initial={assistantRead()}
        />,
        { wrapper },
      );
    show("eu_services");
    expect(
      screen.getByText(sv.tx_quick_review.ai_reverse_charge_non_eu, {
        exact: false,
      }),
    ).toBeDefined();
    cleanup();
    show("non_eu_services");
    expect(screen.queryByText(sv.tx_quick_review.ai_use)).toBeNull();
  });

  it("never asks, and shows nothing, where the company gets no reads", async () => {
    canAsk.value = false;
    const { container } = render(
      <AiCategorizeProposal transactionId="tx-1" open onTake={vi.fn()} />,
      { wrapper },
    );
    expect(container.textContent).toBe("");
    expect(apiFetch).not.toHaveBeenCalled();
    cleanup();
    canAsk.value = true;
    apiFetch.mockResolvedValue(answer({ data: assistantRead() }));
    render(
      <AiCategorizeProposal transactionId="tx-1" open onTake={vi.fn()} />,
      {
        wrapper,
      },
    );
    fireEvent.click(await screen.findByText(sv.tx_quick_review.ai_use));
    expect(apiFetch).toHaveBeenCalledTimes(1);
  });
});
