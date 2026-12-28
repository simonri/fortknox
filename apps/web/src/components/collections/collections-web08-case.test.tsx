// @vitest-environment jsdom
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import {
  type AnchorHTMLAttributes,
  type ReactElement,
  type ReactNode,
  type SelectHTMLAttributes,
  useState,
} from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { CollectionCaseCard } from "@/components/collections/CollectionCaseCard";
import { ConnectionSettingsPanel } from "@/components/collections/ConnectionSettingsPanel";
import {
  ConnectionStatusPanel,
  connectionStatusKey,
} from "@/components/collections/ConnectionStatusPanel";
import { CustomerCollectionsExclusion } from "@/components/collections/CustomerCollectionsExclusion";
import type {
  CollectionCaseView,
  InvoiceCollectionAvailability,
} from "@/components/collections/case-client";
import type {
  CollectionConnectionView,
  CollectionsSettingsData,
} from "@/components/collections/collections-client";
import { HandoverBatchDialog } from "@/components/collections/HandoverBatchDialog";
import { OverdueCollectionBanner } from "@/components/collections/OverdueCollectionBanner";
import type { BatchItem } from "@/lib/collections/batch";
import {
  bankCandidate,
  bankView,
  readinessView,
} from "@/lib/collections/readiness-fixtures";
import sv from "@/messages/sv.json";

/**
 * Fortknox-only cases (Accounted had no test that renders these invoicing.web.08 components): what the case card asks
 * before an action, the connection's steps and rules, the customer's exclusion, the overdue banner and the daily batch.
 */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
const toast = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast }),
}));
const lock = vi.hoisted(() => ({ canWrite: true }));
vi.mock("@/components/ui/viewer-lock", () => ({
  useViewerLock: () => ({
    canWrite: lock.canWrite,
    lockedTitle: lock.canWrite ? undefined : "Läsbehörighet",
  }),
}));
vi.mock("@/components/auth/HrefLink", () => ({
  Link: ({ children, ...rest }: AnchorHTMLAttributes<HTMLAnchorElement>) => (
    <a {...rest}>{children}</a>
  ),
}));
vi.mock("@/components/transactions/BankSyncNowButton", () => ({
  useBankSync: () => ({ hasBankSync: true, isBusy: false, syncAll: vi.fn() }),
}));
// The kit's SettingsSelect is a Radix select, which jsdom cannot open: driven as the native select whose props it takes.
vi.mock("@/components/settings/SettingsRows", async (importOriginal) => ({
  ...(await importOriginal<
    typeof import("@/components/settings/SettingsRows")
  >()),
  SettingsSelect: (
    props: SelectHTMLAttributes<HTMLSelectElement> & { children: ReactNode },
  ) => <select {...props} />,
}));

const PROVIDER = "Acme Inkasso";
const named = (text: string) => text.replaceAll("{provider}", PROVIDER);
const plain = (el: { textContent: string | null }) =>
  (el.textContent ?? "").replace(/\s/g, " ");

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status });
}

function show(ui: ReactElement) {
  return render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      {ui}
    </IntlProvider>,
  );
}

const writes = () =>
  apiFetch.mock.calls
    .filter(([, init]) => init?.method === "POST" || init?.method === "PATCH")
    .map(([path, init]) => ({
      method: init.method,
      path,
      ...(init.body === undefined ? {} : { body: JSON.parse(init.body) }),
    }));
const button = (name: string) =>
  screen.getByRole("button", { name }) as HTMLButtonElement;

beforeEach(() => {
  apiFetch.mockReset();
  toast.mockReset();
  lock.canWrite = true;
});
afterEach(cleanup);

const availability: InvoiceCollectionAvailability = {
  start: "ready",
  enabled: true,
  capability: true,
  sandbox: false,
  obligations: true,
  displayName: PROVIDER,
  markUrl: null,
  portalUrl: null,
  feeSummarySv: null,
  withdrawFreeDays: null,
  connection: null,
};

describe("CollectionCaseCard", () => {
  const t = sv.collections;
  const caseView = (
    overrides: Partial<CollectionCaseView> = {},
  ): CollectionCaseView => ({
    id: "case-1",
    invoiceId: "inv-1",
    origin: "handover",
    startStep: "reminder",
    submissionStatus: "registered",
    caseNumber: "A-77",
    merged: false,
    stage: "reminder",
    decisionKind: null,
    isOpen: true,
    closeReason: null,
    providerStateLabel: null,
    nextActionDate: null,
    nextActionLabel: null,
    actions: [],
    claimAmount: 1250,
    outstandingPrincipal: 1250,
    outstandingTotal: 1310,
    pausedBySweep: false,
    pauseReason: null,
    outstandingMismatch: null,
    possiblePayments: [],
    openedAt: "2026-10-01T08:00:00.000Z",
    closedAt: null,
    lastSyncedAt: null,
    syncError: null,
    forwardIssues: [],
    forwardsInFlight: false,
    events: [],
    ...overrides,
  });
  const card = (
    view: CollectionCaseView,
    props: Partial<Parameters<typeof CollectionCaseCard>[0]> = {},
  ) => (
    <CollectionCaseCard
      invoiceId="inv-1"
      view={view}
      availability={availability}
      withdrawFee={null}
      invoiceStatus="overdue"
      canWrite
      onChanged={vi.fn()}
      onRefresh={vi.fn()}
      onOpenHandover={vi.fn()}
      placement="top"
      {...props}
    />
  );
  const escalation = (bankCheck = bankView()) =>
    json({
      data: {
        escalation: {
          remaining: 1250,
          providerOutstanding: 1250,
          refusal: null,
          bankCheck,
        },
      },
    });

  it("approves the next step only once the bank check answers, and hands the new case back", async () => {
    const next = caseView({ stage: "collection_notice" as never });
    let answer: (res: Response) => void = () => {};
    apiFetch.mockImplementation(async (_path: string, init?: RequestInit) =>
      init?.method === "POST"
        ? json({ data: { case: next } })
        : new Promise<Response>((resolve) => {
            answer = resolve;
          }),
    );
    const onChanged = vi.fn();
    show(
      card(
        caseView({
          actions: ["approve_step"],
          decisionKind: "approve_collection_notice",
        }),
        { onChanged },
      ),
    );
    fireEvent.click(button(t.action_approve));
    const dialog = await screen.findByRole("dialog");
    expect(
      within(dialog).getByText(named(t.approve_notice_title)),
    ).toBeTruthy();
    const confirm = within(dialog).getByRole("button", {
      name: t.action_approve,
    }) as HTMLButtonElement;
    expect(confirm.disabled).toBe(true);
    answer(escalation());
    await waitFor(() => expect(confirm.disabled).toBe(false));
    fireEvent.click(confirm);
    await waitFor(() => expect(onChanged).toHaveBeenCalledWith(next));
    expect(writes()).toEqual([
      {
        method: "POST",
        path: "/invoices/inv-1/collection/actions",
        body: { action: "approve_step" },
      },
    ]);
    expect(toast).toHaveBeenCalledWith({ title: t.action_done });
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  it("holds the approval while a bank row may be the payment", async () => {
    apiFetch.mockImplementation(async () =>
      escalation(
        bankView({ outcome: "candidates", candidates: [bankCandidate("t1")] }),
      ),
    );
    show(
      card(
        caseView({
          actions: ["approve_step"],
          decisionKind: "approve_reminder",
        }),
      ),
    );
    fireEvent.click(button(t.action_approve));
    const dialog = await screen.findByRole("dialog");
    await waitFor(() => expect(plain(dialog)).toContain("Inbetalning"));
    const confirm = within(dialog).getByRole("button", {
      name: t.action_approve,
    }) as HTMLButtonElement;
    expect(confirm.disabled).toBe(true);
    fireEvent.click(
      within(dialog).getByRole("button", { name: t.bank_check_dismiss }),
    );
    expect(confirm.disabled).toBe(false);
    fireEvent.click(confirm);
    await waitFor(() => expect(writes()).toHaveLength(1));
    expect(writes()[0]?.body).toEqual({
      action: "approve_step",
      dismissed_transaction_ids: ["t1"],
    });
  });

  it("shows the withdrawal's fee once the service asks for it, and acknowledges it on the next confirm", async () => {
    const replies = [
      json(
        {
          error: {
            code: "COLLECTION_WITHDRAW_FEE_UNACKNOWLEDGED",
            message: "Avgift.",
          },
        },
        409,
      ),
      json({ data: { case: caseView() } }),
    ];
    apiFetch.mockImplementation(async () => replies.shift());
    show(
      card(caseView({ actions: ["withdraw"] }), {
        withdrawFee: { mayApply: false } as never,
      }),
    );
    fireEvent.click(button(t.action_withdraw));
    await screen.findByRole("dialog");
    expect(screen.queryByText(named(t.withdraw_fee))).toBeNull();
    fireEvent.click(button(t.withdraw_confirm));
    await screen.findByText(named(t.withdraw_fee));
    fireEvent.click(button(t.withdraw_confirm));
    await waitFor(() => expect(writes()).toHaveLength(2));
    expect(writes().map((w) => w.body)).toEqual([
      { action: "withdraw" },
      { action: "withdraw", fee_acknowledged: true },
    ]);
  });

  it("answers a possible payment and a failed report from the card, and offers a viewer neither", async () => {
    const view = caseView({
      actions: ["pause"],
      possiblePayments: [
        {
          id: "hit-1",
          transactionId: "tx 1",
          date: "2026-10-02",
          amount: 500,
          reason: "name",
          pauseState: "paused",
        },
      ],
      forwardIssues: [
        {
          id: "fwd-1",
          kind: "payment",
          issue: "failed",
          operation: "report",
          amount: 300,
          ignoredAmount: null,
          paymentDate: "2026-10-03",
          lastError: null,
        },
      ],
    });
    apiFetch.mockImplementation(async () => json({ data: { case: view } }));
    const { unmount } = show(card(view));
    expect(
      screen
        .getByRole("link", { name: t.possible_payment_book })
        .getAttribute("href"),
    ).toBe("/transactions?highlight=tx%201");
    fireEvent.click(button(t.possible_payment_dismiss));
    await waitFor(() => expect(writes()).toHaveLength(1));
    await waitFor(() => expect(button(t.forward_retry).disabled).toBe(false));
    fireEvent.click(button(t.forward_retry));
    await waitFor(() => expect(writes()).toHaveLength(2));
    expect(writes().map((w) => w.path)).toEqual([
      "/invoices/inv-1/collection/possible-payments",
      "/invoices/inv-1/collection/forwards",
    ]);
    unmount();
    show(card(view, { canWrite: false }));
    for (const name of [
      t.possible_payment_dismiss,
      t.forward_retry,
      t.action_pause,
    ])
      expect(screen.queryByRole("button", { name })).toBeNull();
  });

  it("offers a refused handover again only while the invoice is owed", () => {
    const failed = caseView({ submissionStatus: "failed" });
    const onOpenHandover = vi.fn();
    const { unmount } = show(card(failed, { onOpenHandover }));
    fireEvent.click(button(t.card_retry));
    expect(onOpenHandover).toHaveBeenCalledOnce();
    unmount();
    show(card(failed, { invoiceStatus: "paid" }));
    expect(screen.queryByRole("button", { name: t.card_retry })).toBeNull();
  });
});

const connection = (
  overrides: Partial<CollectionConnectionView> = {},
): CollectionConnectionView => ({
  id: "conn-1",
  route: "fake",
  displayName: PROVIDER,
  state: "active",
  subStatus: null,
  health: "ok",
  healthCause: null,
  healthAction: null,
  providerTerms: null,
  catalogueTermsVersion: "v3",
  termsVersion: "v3",
  consentedAt: "2026-10-01T08:00:00.000Z",
  submittedAt: "2026-10-01T08:00:00.000Z",
  activatedAt: "2026-10-02T08:00:00.000Z",
  onboarded: true,
  settings: {
    minimumAmount: 100,
    defaultStartStep: "reminder",
    reminderFeeTermsSince: null,
    lateInterestPercent: null,
    lateInterestAgreedSince: null,
    distributionEnabled: false,
    ladderMode: "staged",
    ladderDaysAfterDue: 10,
    clearingAccount: "1689",
    payoutAccount: "1930",
    autoBookCollectedPayments: false,
    autoBookSettlements: false,
  },
  ...overrides,
});
const settingsData = (overrides: Record<string, unknown> = {}) =>
  ({
    availability: {
      displayName: PROVIDER,
      markUrl: null,
      ladderEnabled: true,
      deliveryEnabled: false,
      obligations: false,
      provider: { features: { startSteps: ["reminder", "collection"] } },
    },
    provider: null,
    canManage: true,
    ...overrides,
  }) as unknown as CollectionsSettingsData;

describe("ConnectionStatusPanel", () => {
  const t = sv.settings_collections;
  const panel = (
    view: CollectionConnectionView,
    onChanged = vi.fn(),
    data = settingsData(),
  ) => (
    <ConnectionStatusPanel
      data={data}
      connection={view}
      onChanged={onChanged}
    />
  );

  it("names where the connection stands", () => {
    const key = (o: Partial<CollectionConnectionView>) =>
      connectionStatusKey(connection(o));
    expect(key({ state: "active" })).toBe("status_active");
    expect(key({ state: "disconnected" })).toBe("status_disconnected");
    const pending = { state: "pending" as never };
    expect(key({ ...pending, subStatus: "rejected" })).toBe("status_rejected");
    expect(key({ ...pending, subStatus: "awaiting_kyc" })).toBe(
      "status_awaiting_kyc",
    );
    expect(key(pending)).toBe("status_submitted");
    expect(key({ ...pending, submittedAt: null, onboarded: false })).toBe(
      "status_not_started",
    );
  });

  it("accepts the provider's version of the terms, once ticked", async () => {
    apiFetch.mockImplementation(async () => json({ data: {} }));
    const onChanged = vi.fn();
    show(
      panel(
        connection({
          state: "pending" as never,
          subStatus: "awaiting_terms",
          providerTerms: { version: "v4", url: "https://acme.example/v4" },
        } as never),
        onChanged,
      ),
    );
    expect(button(t.terms_accept_button).disabled).toBe(true);
    fireEvent.click(screen.getByRole("checkbox"));
    fireEvent.click(button(t.terms_accept_button));
    await waitFor(() => expect(onChanged).toHaveBeenCalledOnce());
    expect(writes()).toEqual([
      {
        method: "POST",
        path: "/settings/collections/terms",
        body: { termsVersion: "v4", accept: true },
      },
    ]);
  });

  it("opens the signing in a tab of its own, and closes the tab when there is no link", async () => {
    const tab = { opener: {}, location: { href: "" }, close: vi.fn() };
    const open = vi.spyOn(window, "open").mockReturnValue(tab as never);
    apiFetch.mockImplementationOnce(async () => json({ data: {} }));
    show(
      panel(
        connection({
          state: "pending" as never,
          subStatus: "awaiting_signature",
        }),
      ),
    );
    fireEvent.click(button(t.sign));
    await waitFor(() => expect(tab.close).toHaveBeenCalledOnce());
    apiFetch.mockImplementationOnce(async () =>
      json({ data: { signUrl: "https://acme.example/sign" } }),
    );
    fireEvent.click(button(t.sign));
    await screen.findByText(t.sign_opened);
    expect(tab.location.href).toBe("https://acme.example/sign");
    expect(tab.opener).toBeNull();
    open.mockRestore();
  });

  it("offers a member nothing to do", () => {
    show(
      panel(
        connection({
          state: "pending" as never,
          subStatus: "awaiting_signature",
        }),
        vi.fn(),
        settingsData({ canManage: false }),
      ),
    );
    expect(screen.queryAllByRole("button")).toEqual([]);
  });
});

describe("ConnectionSettingsPanel", () => {
  const t = sv.settings_collections;
  const panel = (data = settingsData(), onChanged = vi.fn()) => (
    <ConnectionSettingsPanel
      data={data}
      connection={connection()}
      onChanged={onChanged}
    />
  );

  it("shows the collection notice as the first step until a reminder fee is agreed, and saves the stored choice", async () => {
    apiFetch.mockImplementation(async () => json({ data: {} }));
    show(panel());
    const step = screen.getByLabelText(t.rule_start_step) as HTMLSelectElement;
    expect(step.value).toBe("collection");
    fireEvent.change(screen.getByLabelText(t.rule_reminder_fee_since), {
      target: { value: "2026-01-01" },
    });
    expect(step.value).toBe("reminder");
    fireEvent.change(screen.getByLabelText(t.rule_minimum), {
      target: { value: "250,50" },
    });
    fireEvent.click(button(t.save));
    await waitFor(() => expect(writes()).toHaveLength(1));
    expect(writes()[0]).toEqual({
      method: "PATCH",
      path: "/settings/collections",
      body: {
        minimumAmount: 250.5,
        defaultStartStep: "reminder",
        reminderFeeTermsSince: "2026-01-01",
        lateInterest: null,
      },
    });
  });

  it("refuses a clearing account that is no receivable account before anything is sent", () => {
    show(panel());
    fireEvent.change(
      screen.getByLabelText(named(t.clearing_account), { exact: true }),
      { target: { value: "1930" } },
    );
    fireEvent.click(button(t.save));
    expect(screen.getByText(t.error_invalid_clearing_account)).toBeTruthy();
    expect(apiFetch).not.toHaveBeenCalled();
  });

  it("saves the ladder's days on leaving the field, inside 1 to 60", async () => {
    apiFetch.mockImplementation(async () => json({ data: {} }));
    show(panel());
    const days = screen.getByLabelText(t.ladder_days);
    fireEvent.change(days, { target: { value: "61" } });
    fireEvent.blur(days);
    expect(screen.getByText(t.ladder_days_invalid)).toBeTruthy();
    expect(apiFetch).not.toHaveBeenCalled();
    fireEvent.change(days, { target: { value: "14" } });
    fireEvent.blur(days);
    await waitFor(() =>
      expect(writes().map((w) => w.body)).toEqual([{ ladderDaysAfterDue: 14 }]),
    );
  });

  it("does not end the connection while something is open at the provider", () => {
    const data = settingsData();
    show(
      panel({
        ...data,
        availability: { ...data.availability, obligations: true },
      }),
    );
    expect(button(t.disconnect).disabled).toBe(true);
    expect(screen.getByText(t.disconnect_blocked)).toBeTruthy();
  });
});

describe("CustomerCollectionsExclusion", () => {
  const t = sv.customers;
  function Exclusion({ canWrite = true }: { canWrite?: boolean }) {
    const [excluded, setExcluded] = useState(false);
    return (
      <CustomerCollectionsExclusion
        customerId="cust-1"
        excluded={excluded}
        canWrite={canWrite}
        onSaved={setExcluded}
      />
    );
  }

  it("stays away while collections is not offered", async () => {
    apiFetch.mockImplementation(async () =>
      json({ data: { start: "hidden" } }),
    );
    show(<Exclusion />);
    await waitFor(() => expect(apiFetch).toHaveBeenCalledOnce());
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(screen.queryByRole("switch")).toBeNull();
  });

  it("saves the flag and shows what the server stored; a refusal leaves it", async () => {
    let refuse = true;
    apiFetch.mockImplementation(async (_path: string, init?: RequestInit) => {
      if (init?.method !== "PATCH") return json({ data: { start: "ready" } });
      return refuse
        ? json({ error: { code: "X", message: "Nej." } }, 500)
        : json({ data: { collections_excluded: true } });
    });
    show(<Exclusion />);
    const toggle = await screen.findByRole("switch");
    fireEvent.click(toggle);
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        expect.objectContaining({
          title: t.collections_excluded_failed,
          variant: "destructive",
        }),
      ),
    );
    expect(toggle.getAttribute("aria-checked")).toBe("false");
    refuse = false;
    await waitFor(() =>
      expect((toggle as HTMLButtonElement).disabled).toBe(false),
    );
    fireEvent.click(toggle);
    await waitFor(() =>
      expect(toggle.getAttribute("aria-checked")).toBe("true"),
    );
    expect(writes()[1]).toEqual({
      method: "PATCH",
      path: "/customers/cust-1/collections-exclusion",
      body: { excluded: true },
    });
    expect(toast).toHaveBeenLastCalledWith({
      title: t.collections_excluded_on,
    });
  });
});

describe("OverdueCollectionBanner", () => {
  const t = sv.collections;
  const banner = (
    props: Partial<Parameters<typeof OverdueCollectionBanner>[0]> = {},
  ) => (
    <OverdueCollectionBanner
      invoiceId="inv-1"
      invoice={{
        status: "overdue",
        due_date: "2026-09-01",
        remaining_amount: 1500,
        currency: "SEK",
      }}
      availability={availability}
      openCase={null}
      canWrite
      canManage
      today="2026-10-06"
      onSend={vi.fn()}
      {...props}
    />
  );

  it("shows what is owed, then the checked claim and the bank check, and sends from its one button", async () => {
    apiFetch.mockImplementation(async () =>
      json({ data: { readiness: readinessView() } }),
    );
    const onSend = vi.fn();
    show(banner({ onSend }));
    const region = screen.getByRole("region");
    expect(plain(region)).toContain("1 500");
    expect(plain(region)).toContain("35 dagar");
    expect(plain(region)).toContain(t.banner_bank_checking);
    await waitFor(() => expect(plain(region)).toContain(t.banner_bank_clear));
    expect(plain(region)).toContain("1 250");
    fireEvent.click(button(named(t.banner_send_reminder)));
    expect(onSend).toHaveBeenCalledOnce();
  });

  it("points at today's run instead of a second send", () => {
    show(banner({ batchItem: { kind: "open", start_step: "reminder" } }));
    expect(
      screen
        .getByRole("link", { name: t.banner_in_batch_link })
        .getAttribute("href"),
    ).toBe("/pending?review=collections_daily_batch");
    expect(screen.queryByRole("button")).toBeNull();
    expect(apiFetch).not.toHaveBeenCalled();
  });

  it("offers activation to who may activate, and tells the others who can", () => {
    const activate = { ...availability, start: "activate" as const };
    const { unmount } = show(banner({ availability: activate }));
    expect(screen.getByRole("link").getAttribute("href")).toBe(
      "/settings/collections",
    );
    unmount();
    show(banner({ availability: activate, canManage: false }));
    expect(screen.queryByRole("link")).toBeNull();
    expect(screen.getByText(t.banner_activate_ask)).toBeTruthy();
  });
});

describe("HandoverBatchDialog", () => {
  const t = sv.collections;
  const item = (id: string, number: string, amount: number): BatchItem => ({
    kind: "open",
    invoice_id: id,
    case_id: null,
    invoice_number: number,
    customer_name: "Kund AB",
    due_date: "2026-09-01",
    remaining_amount: amount,
    start_step: "reminder",
    decision_kind: null,
    reminder_fee_agreed: true,
    bank_check: "pass",
  });
  const batch = (items: BatchItem[], status = "pending") => ({
    data: {
      id: "op-1",
      status,
      created_at: "2026-10-06T05:00:00.000Z",
      batch_date: "2026-10-06",
      items,
      excluded: [],
      removed: [],
    },
  });
  const a = item("a", "1041", 1000);
  const b = item("b", "1042", 200);
  const send = (count: string) => button(`Skicka ${count}`);
  const type = () =>
    fireEvent.change(screen.getByRole("textbox"), {
      target: { value: "Skicka " },
    });
  function respond(commit: () => Response) {
    apiFetch.mockImplementation(async (path: string, init: RequestInit) => {
      if (path === "/collections/availability")
        return json({ data: { displayName: PROVIDER, sandbox: false } });
      if (init.method === "GET") return json(batch([a, b]));
      if (init.method === "PATCH") return json(batch([b]));
      return commit();
    });
  }

  it("takes the unticked out, then approves, and says which were skipped and why", async () => {
    respond(() =>
      json({
        data: {
          batch_date: "2026-10-06",
          done: [],
          skipped: [
            { invoice_id: "b", kind: "open", reason: "changed", code: "X" },
          ],
          done_count: 0,
          skipped_count: 1,
        },
      }),
    );
    const onCommitted = vi.fn();
    show(
      <HandoverBatchDialog
        operationId="op-1"
        open
        onOpenChange={vi.fn()}
        onCommitted={onCommitted}
      />,
    );
    fireEvent.click(
      await screen.findByRole("checkbox", { name: "Skicka faktura 1041" }),
    );
    expect(plain(screen.getByRole("dialog"))).toContain("200 kr att kräva");
    expect(send("en faktura").disabled).toBe(true);
    type();
    expect(send("en faktura").disabled).toBe(false);
    fireEvent.click(send("en faktura"));
    await screen.findByText(t.batch_skip_changed);
    expect(writes()).toEqual([
      {
        method: "PATCH",
        path: "/pending-operations/op-1/items",
        body: { remove_invoice_ids: ["a"] },
      },
      { method: "POST", path: "/pending-operations/op-1/commit" },
    ]);
    expect(plain(screen.getByRole("dialog"))).toContain("1042 Kund AB");
    expect(onCommitted).toHaveBeenCalledOnce();
  });

  it("shows a refused approval and reads the batch again", async () => {
    respond(() =>
      json({ error: { code: "X", message: "Redan godkänd." } }, 409),
    );
    const onCommitted = vi.fn();
    show(
      <HandoverBatchDialog
        operationId="op-1"
        open
        onOpenChange={vi.fn()}
        onCommitted={onCommitted}
      />,
    );
    await screen.findByText(t.batch_kind_open);
    type();
    fireEvent.click(send("2 fakturor"));
    await waitFor(() =>
      expect(
        apiFetch.mock.calls.filter(
          ([path, init]) => path.endsWith("/items") && init.method === "GET",
        ),
      ).toHaveLength(2),
    );
    expect(writes().map((w) => w.method)).toEqual(["POST"]);
    expect(
      screen.getByRole("dialog").querySelector(".text-destructive"),
    ).toBeTruthy();
    expect(onCommitted).not.toHaveBeenCalled();
  });

  it("does not let a viewer approve", async () => {
    lock.canWrite = false;
    respond(() => json({}));
    show(
      <HandoverBatchDialog operationId="op-1" open onOpenChange={vi.fn()} />,
    );
    await screen.findByText(t.batch_kind_open);
    type();
    expect(send("2 fakturor").disabled).toBe(true);
    expect(send("2 fakturor").title).toBe("Läsbehörighet");
  });
});
