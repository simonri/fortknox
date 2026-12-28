// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  createMemoryHistory,
  createRootRoute,
  createRouter,
  RouterProvider,
} from "@tanstack/react-router";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
} from "@testing-library/react";
import type { ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  collectionsErrorMessageFor,
  providerWords,
} from "@/components/collections/collections-client";
import {
  type CompanyContextValue,
  CompanyProvider,
} from "@/contexts/CompanyContext";
import sv from "@/messages/sv.json";
import {
  type AnpassaPackage,
  AnpassaSettingsContent,
} from "./AnpassaSettingsContent";
import { AttestSettingsContent } from "./AttestSettingsContent";
import { BankPaymentsSettingsContent } from "./BankPaymentsSettingsContent";
import { CollectionsSettingsContent } from "./CollectionsSettingsContent";
import { DataSharingSettingsContent } from "./DataSharingSettingsContent";

/**
 * Fortknox-only cases (Accounted had no test for these tenancy.web.09 sections): each section's reads and writes
 * over the API, the owner/admin gates, and the retry and refresh paths that replace Next's router.refresh().
 */

const toastMock = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast: toastMock }),
  toast: toastMock,
}));
const refreshMock = vi.hoisted(() => vi.fn());
vi.mock("@/lib/navigation/app-router", () => ({
  useAppRouter: () => ({
    push: vi.fn(),
    replace: vi.fn(),
    refresh: refreshMock,
  }),
}));

// The kit's SettingsSelect is a Radix select, which jsdom cannot open; the sections' selects are driven as the
// native select whose props it takes.
vi.mock("@/components/settings/SettingsRows", async (importOriginal) => {
  const original =
    await importOriginal<typeof import("@/components/settings/SettingsRows")>();
  return {
    ...original,
    SettingsSelect: ({
      wrapperClassName: _wrapper,
      ...props
    }: React.SelectHTMLAttributes<HTMLSelectElement> & {
      wrapperClassName?: string;
    }) => <select {...props} />,
  };
});

const COMPANY: CompanyContextValue = {
  company: { id: "c1", name: "Acme AB", entity_type: "aktiebolag" },
  role: "owner",
  companies: [],
  isTeamMember: false,
  team: null,
  isSandbox: false,
  capabilities: [],
  assistantAvailable: true,
  trialEndsAt: null,
  entitlementState: "paid",
  trialExpiredAt: null,
};

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

interface Call {
  method: string;
  path: string;
  body: unknown;
}
const calls: Call[] = [];
let respond: (call: Call) => Response | undefined = () => undefined;
let queryClient: QueryClient;

beforeEach(() => {
  calls.length = 0;
  toastMock.mockReset();
  refreshMock.mockReset();
  respond = () => undefined;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const request = new Request(
        input instanceof Request ? input : String(input),
        init,
      );
      const text = await request.text();
      const call = {
        method: request.method,
        path: new URL(request.url).pathname,
        body: text ? JSON.parse(text) : undefined,
      };
      calls.push(call);
      return respond(call) ?? json({ data: null });
    }),
  );
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

async function renderAt(
  node: () => ReactNode,
  company: CompanyContextValue = COMPANY,
) {
  queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const router = createRouter({
    routeTree: createRootRoute({
      component: () => (
        <QueryClientProvider client={queryClient}>
          <IntlProvider locale="sv" messages={sv} onError={() => {}}>
            <CompanyProvider value={company}>{node()}</CompanyProvider>
          </IntlProvider>
        </QueryClientProvider>
      ),
    }),
    history: createMemoryHistory({ initialEntries: ["/settings"] }),
  });
  render(<RouterProvider router={router} />);
  await act(() => router.load());
  await settle();
}

async function settle() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
}

const writes = () =>
  calls
    .filter((c) => c.method !== "GET")
    .map((c) => ({ method: c.method, path: c.path, body: c.body }));

describe("DataSharingSettingsContent", () => {
  const t = sv.settings_data_sharing;

  it("saves a switch with PATCH /settings/data-sharing and takes the answer's choices", async () => {
    respond = (call) =>
      call.method === "PATCH"
        ? json({ data: { ai: true, pooling: false, contribution: false } })
        : undefined;
    await renderAt(() => (
      <DataSharingSettingsContent
        initialChoices={{ ai: true, pooling: true, contribution: false }}
      />
    ));
    expect(screen.getByRole("heading", { name: t.title })).toBeTruthy();
    const pooling = screen.getByRole("switch", { name: t.pooling_label });
    expect(pooling.getAttribute("aria-checked")).toBe("true");
    fireEvent.click(pooling);
    await settle();
    expect(writes()).toEqual([
      {
        method: "PATCH",
        path: "/settings/data-sharing",
        body: { pooling: false },
      },
    ]);
    expect(pooling.getAttribute("aria-checked")).toBe("false");
    expect(toastMock).toHaveBeenCalledWith({ title: t.pooling_off_toast });
    // Only the AI switch changes what the menu shows.
    expect(refreshMock).not.toHaveBeenCalled();
  });

  it("refreshes the shell after the AI switch moves", async () => {
    respond = (call) =>
      call.method === "PATCH"
        ? json({ data: { ai: false, pooling: true, contribution: false } })
        : undefined;
    await renderAt(() => (
      <DataSharingSettingsContent
        initialChoices={{ ai: true, pooling: true, contribution: false }}
      />
    ));
    fireEvent.click(screen.getByRole("switch", { name: t.ai_label }));
    await settle();
    expect(refreshMock).toHaveBeenCalledTimes(1);
    expect(toastMock).toHaveBeenCalledWith({ title: t.ai_off_toast });
  });

  it("toasts the server's sentence and keeps the state when the save is refused", async () => {
    respond = (call) =>
      call.method === "PATCH"
        ? json(
            {
              error: {
                code: "FORBIDDEN",
                message: "Nej",
                message_en: "No",
              },
            },
            403,
          )
        : undefined;
    await renderAt(() => (
      <DataSharingSettingsContent
        initialChoices={{ ai: true, pooling: true, contribution: false }}
      />
    ));
    const contribution = screen.getByRole("switch", {
      name: t.contribution_label,
    });
    fireEvent.click(contribution);
    await settle();
    expect(contribution.getAttribute("aria-checked")).toBe("false");
    expect(toastMock).toHaveBeenCalledWith(
      expect.objectContaining({ title: t.save_failed, variant: "destructive" }),
    );
  });

  it("shows the switches read-only to a member", async () => {
    await renderAt(
      () => (
        <DataSharingSettingsContent
          initialChoices={{ ai: true, pooling: true, contribution: false }}
        />
      ),
      { ...COMPANY, role: "member" },
    );
    for (const name of [t.ai_label, t.pooling_label, t.contribution_label])
      expect(
        (screen.getByRole("switch", { name }) as HTMLButtonElement).disabled,
      ).toBe(true);
  });

  it("offers a retry when the choices could not be read, which refetches the page's query", async () => {
    await renderAt(() => <DataSharingSettingsContent initialChoices={null} />);
    const invalidate = vi.spyOn(queryClient, "invalidateQueries");
    fireEvent.click(screen.getByRole("button", { name: sv.common.retry }));
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: ["settings", "data-sharing"],
    });
    expect(refreshMock).toHaveBeenCalledTimes(1);
  });
});

describe("AnpassaSettingsContent", () => {
  const t = sv.settings_anpassa;
  const PACKAGES: AnpassaPackage[] = [
    {
      id: "bookkeeping",
      switchable: false,
      availability: "on",
      switchedOff: false,
      openObligations: [],
      switchOnBlocked: null,
    },
    {
      id: "payroll",
      switchable: true,
      availability: "on",
      switchedOff: false,
      openObligations: [],
      switchOnBlocked: null,
    },
    {
      id: "assets",
      switchable: true,
      availability: "off",
      switchedOff: true,
      openObligations: [],
      switchOnBlocked: null,
    },
  ];
  const name = (id: keyof typeof t.packages) => t.packages[id].name;
  const fill = (text: string, values: Record<string, string>) =>
    text.replace(/\{(\w+)\}/g, (_, k: string) => values[k] ?? "");

  const renderPage = (packages: AnpassaPackage[] | null = PACKAGES) =>
    renderAt(() => (
      <AnpassaSettingsContent
        profileNameSv="Aktiebolag"
        profileName="Limited company"
        packages={packages}
      />
    ));

  it("stages a switch-on with POST /packages/:id, commits it and refreshes", async () => {
    respond = (call) => {
      if (call.path === "/packages/assets")
        return json({ data: { pending_operation_id: "op-1" } });
      if (call.path === "/pending-operations/op-1/commit")
        return json({ data: {} });
      return undefined;
    };
    await renderPage();
    expect(
      (screen.getByLabelText(t.profile_label) as HTMLInputElement).value,
    ).toBe("Aktiebolag");
    fireEvent.click(
      screen.getByRole("switch", {
        name: fill(t.switch_aria, { name: name("assets") }),
      }),
    );
    await settle();
    expect(writes()).toEqual([
      { method: "POST", path: "/packages/assets", body: { enabled: true } },
      {
        method: "POST",
        path: "/pending-operations/op-1/commit",
        body: undefined,
      },
    ]);
    expect(toastMock).toHaveBeenCalledWith({
      title: fill(t.switched_on, { name: name("assets") }),
    });
    expect(refreshMock).toHaveBeenCalledTimes(1);
  });

  it("asks before switching off, listing what the dry run says is still open", async () => {
    respond = (call) => {
      if (
        call.path === "/packages/payroll" &&
        (call.body as { dry_run?: boolean }).dry_run
      )
        return json({
          data: { open_obligations: ["unpaid_customer_invoices"] },
        });
      if (call.path === "/packages/payroll")
        return json({ data: { pending_operation_id: "op-2" } });
      if (call.path === "/pending-operations/op-2/commit")
        return json({ data: { winding_down: true } });
      return undefined;
    };
    await renderPage();
    fireEvent.click(
      screen.getByRole("switch", {
        name: fill(t.switch_aria, { name: name("payroll") }),
      }),
    );
    await settle();
    expect(writes()).toEqual([
      {
        method: "POST",
        path: "/packages/payroll",
        body: { enabled: false, dry_run: true },
      },
    ]);
    expect(
      screen.getByText(t.obligations.unpaid_customer_invoices),
    ).toBeTruthy();
    fireEvent.click(
      screen.getByRole("button", {
        name: fill(t.off_dialog_confirm, { name: name("payroll") }),
      }),
    );
    await settle();
    expect(writes().slice(1)).toEqual([
      { method: "POST", path: "/packages/payroll", body: { enabled: false } },
      {
        method: "POST",
        path: "/pending-operations/op-2/commit",
        body: undefined,
      },
    ]);
    expect(toastMock).toHaveBeenCalledWith(
      expect.objectContaining({
        title: fill(t.winding_down_toast, { name: name("payroll") }),
      }),
    );
  });

  it("adds the waiting-for-an-admin line when the commit is refused with 403", async () => {
    respond = (call) => {
      if (call.path === "/packages/assets")
        return json({ data: { pending_operation_id: "op-3" } });
      if (call.path === "/pending-operations/op-3/commit")
        return json(
          { error: { code: "FORBIDDEN", message: "Nej.", message_en: "No." } },
          403,
        );
      return undefined;
    };
    await renderPage();
    fireEvent.click(
      screen.getByRole("switch", {
        name: fill(t.switch_aria, { name: name("assets") }),
      }),
    );
    await settle();
    const toast = toastMock.mock.calls[0]?.[0] as {
      title: string;
      description: string;
    };
    expect(toast.title).toBe(fill(t.switch_failed, { name: name("assets") }));
    expect(toast.description.endsWith(t.waiting_for_admin)).toBe(true);
    expect(refreshMock).not.toHaveBeenCalled();
  });

  it("keeps the always-on package locked and every switch read-only for a member", async () => {
    await renderAt(
      () => (
        <AnpassaSettingsContent
          profileNameSv="Aktiebolag"
          profileName="Limited company"
          packages={PACKAGES}
        />
      ),
      { ...COMPANY, role: "member" },
    );
    expect(
      (screen.getByRole("switch", { name: t.always_on }) as HTMLButtonElement)
        .disabled,
    ).toBe(true);
    expect(
      (
        screen.getByRole("switch", {
          name: fill(t.switch_aria, { name: name("payroll") }),
        }) as HTMLButtonElement
      ).disabled,
    ).toBe(true);
  });

  it("retries a failed read by refetching the page's query", async () => {
    await renderPage(null);
    const invalidate = vi.spyOn(queryClient, "invalidateQueries");
    fireEvent.click(screen.getByRole("button", { name: sv.common.retry }));
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: ["settings", "anpassa"],
    });
  });
});

describe("CollectionsSettingsContent", () => {
  const t = sv.settings_collections;
  const settings = (over: Record<string, unknown> = {}) => ({
    availability: {
      obligations: false,
      sandbox: false,
      start: "activate",
      connection: null,
      displayName: "Inkasso AB",
    },
    connection: null,
    provider: {
      profile: { termsVersion: "v1", feeSummarySv: "100 kr per ärende" },
      features: { stepApprovalAction: true },
    },
    activation: {},
    canManage: true,
    ...over,
  });
  const answer = (data: unknown) => (call: Call) =>
    call.path === "/settings/collections" ? json({ data }) : undefined;

  it("offers the activation to an owner when the provider is offered, with its fees", async () => {
    respond = answer(settings());
    await renderAt(() => <CollectionsSettingsContent />);
    expect(screen.getByRole("heading", { name: t.title })).toBeTruthy();
    expect(screen.getByText(t.status_not_started)).toBeTruthy();
    expect(screen.getByText("100 kr per ärende")).toBeTruthy();
    expect(screen.getByRole("button", { name: t.activate })).toBeTruthy();
    expect(calls.map((c) => c.path)).toContain("/settings/collections");
  });

  it("says only an owner or admin activates, to a member", async () => {
    respond = answer(settings({ canManage: false }));
    await renderAt(() => <CollectionsSettingsContent />);
    expect(screen.getByText(t.admin_only)).toBeTruthy();
    expect(screen.queryByRole("button", { name: t.activate })).toBeNull();
  });

  it("says collections is not offered when the provider lacks the approval step", async () => {
    respond = answer(
      settings({
        provider: {
          profile: { termsVersion: "v1" },
          features: { stepApprovalAction: false },
        },
      }),
    );
    await renderAt(() => <CollectionsSettingsContent />);
    expect(
      screen.getByText(t.unavailable_not_offered, { exact: false }),
    ).toBeTruthy();
  });

  it("says collections is not switched on while the installation keeps it hidden", async () => {
    respond = answer(
      settings({
        availability: {
          obligations: false,
          start: "hidden",
          connection: null,
          displayName: null,
        },
      }),
    );
    await renderAt(() => <CollectionsSettingsContent />);
    expect(screen.getByText(t.unavailable, { exact: false })).toBeTruthy();
  });

  it("shows a degraded connection's cause, lower-cased after the provider's name", async () => {
    respond = answer(
      settings({
        connection: {
          id: "k1",
          displayName: "Inkasso AB",
          state: "active",
          subStatus: null,
          health: "degraded",
          healthCause: "COLLECTIONS_DISABLED",
          healthAction: null,
          submittedAt: "2026-11-01",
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
        },
      }),
    );
    await renderAt(() => <CollectionsSettingsContent />);
    expect(
      screen.getByText(
        "Kopplingen till Inkasso AB har problem: inkasso är inte tillgängligt just nu.",
      ),
    ).toBeTruthy();
  });

  it("offers a retry when the settings could not be read, and reads again", async () => {
    respond = (call) =>
      call.path === "/settings/collections"
        ? json({ error: { code: "X", message: "x" } }, 500)
        : undefined;
    await renderAt(() => <CollectionsSettingsContent />);
    respond = answer(settings());
    fireEvent.click(screen.getByRole("button", { name: sv.common.retry }));
    await settle();
    expect(
      calls.filter((c) => c.path === "/settings/collections"),
    ).toHaveLength(2);
    expect(screen.getByRole("button", { name: t.activate })).toBeTruthy();
  });

  it("names the provider with its Swedish possessive and the neutral word as fallback", () => {
    expect(providerWords("Inkasso AB", "sv")).toEqual({
      provider: "Inkasso AB",
      providerOwner: "Inkasso ABs",
    });
    expect(providerWords("Kredix", "sv").providerOwner).toBe("Kredix");
    expect(providerWords(null, "en")).toEqual({
      provider: "the collection agency",
      providerOwner: "the collection agency's",
    });
    expect(collectionsErrorMessageFor(null, "Inkasso AB")).toBe("");
    expect(
      collectionsErrorMessageFor("SOMETHING_UNKNOWN", "Inkasso AB").length,
    ).toBeGreaterThan(0);
  });
});

describe("AttestSettingsContent", () => {
  const t = sv.settings_attest;
  const fill = (text: string, values: Record<string, string>) =>
    text.replace(/\{(\w+)\}/g, (_, k: string) => values[k] ?? "");
  const data = (over: Record<string, unknown> = {}) => ({
    policy: {
      enabled: true,
      threshold_amount: 5000,
      mode: "any",
      attesters: ["u1"],
      preparer_may_attest: false,
      two_step_from_sek: null,
    },
    candidates: [
      { user_id: "u1", name: "Anna", email: "anna@acme.se", role: "owner" },
      { user_id: "u2", name: "Bo", email: "bo@acme.se", role: "member" },
    ],
    limits: { u1: null },
    projects: [],
    substitutes: [],
    user_id: "u1",
    can_edit: true,
    mail_enabled: false,
    accounting_method: "accrual",
    ...over,
  });

  it("reads the policy and saves the edited draft with PUT", async () => {
    respond = (call) => {
      if (call.path === "/supplier-invoices/attest-policy")
        return json({ data: data() });
      return undefined;
    };
    await renderAt(() => <AttestSettingsContent />);
    const threshold = screen.getByLabelText(t.threshold_label, {
      exact: false,
    }) as HTMLInputElement;
    expect(threshold.value).toBe("5000");
    fireEvent.change(threshold, { target: { value: "1 250,50" } });
    fireEvent.click(
      screen.getByRole("switch", {
        name: fill(t.attester_toggle, { name: "Bo" }),
      }),
    );
    fireEvent.change(
      screen.getByLabelText(fill(t.limit_label, { name: "Bo" })),
      { target: { value: "20000" } },
    );
    fireEvent.click(screen.getByRole("button", { name: t.save }));
    await settle();
    expect(writes()).toEqual([
      {
        method: "PUT",
        path: "/supplier-invoices/attest-policy",
        body: {
          enabled: true,
          threshold_amount: 1250.5,
          mode: "any",
          attesters: ["u1", "u2"],
          preparer_may_attest: false,
          two_step_from_sek: null,
          limits: [
            { user_id: "u1", max_amount_sek: null },
            { user_id: "u2", max_amount_sek: 20000 },
          ],
          pre_attesters: [],
          project_attesters: [],
        },
      },
    ]);
  });

  it("refuses to save a threshold that is not an amount", async () => {
    respond = (call) =>
      call.path === "/supplier-invoices/attest-policy"
        ? json({ data: data() })
        : undefined;
    await renderAt(() => <AttestSettingsContent />);
    fireEvent.change(
      screen.getByLabelText(t.threshold_label, { exact: false }),
      { target: { value: "-5" } },
    );
    expect(screen.getAllByText(t.threshold_invalid).length).toBeGreaterThan(0);
    expect(
      (screen.getByRole("button", { name: t.save }) as HTMLButtonElement)
        .disabled,
    ).toBe(true);
  });

  it("says kontantmetoden has no attest step and locks the policy", async () => {
    respond = (call) =>
      call.path === "/supplier-invoices/attest-policy"
        ? json({ data: data({ accounting_method: "cash" }) })
        : undefined;
    await renderAt(() => <AttestSettingsContent />);
    expect(screen.getByText(t.cash_method_note)).toBeTruthy();
    expect(
      (
        screen.getByRole("switch", {
          name: t.enabled_label,
        }) as HTMLButtonElement
      ).disabled,
    ).toBe(true);
    expect(screen.queryByText(t.mail_label)).toBeNull();
  });

  it("saves the attest mail switch on its own", async () => {
    respond = (call) => {
      if (call.path === "/supplier-invoices/attest-policy")
        return json({ data: data() });
      if (call.path === "/supplier-invoices/attest-policy/mail")
        return json({ data: { enabled: true } });
      return undefined;
    };
    await renderAt(() => <AttestSettingsContent />);
    const mail = screen.getByRole("switch", { name: t.mail_label });
    fireEvent.click(mail);
    await settle();
    expect(writes()).toEqual([
      {
        method: "PUT",
        path: "/supplier-invoices/attest-policy/mail",
        body: { enabled: true },
      },
    ]);
    expect(mail.getAttribute("aria-checked")).toBe("true");
  });

  it("adds a substitute with POST and takes the section as it now reads", async () => {
    const substitute = {
      id: "s1",
      user_id: "u1",
      substitute_user_id: "u2",
      starts_on: "2026-12-20",
      ends_on: "2027-01-06",
      active: false,
    };
    respond = (call) => {
      if (
        call.path === "/supplier-invoices/attest-policy" &&
        call.method === "GET"
      )
        return json({ data: data() });
      if (call.path === "/supplier-invoices/attest-policy/substitutes")
        return json({ data: data({ substitutes: [substitute] }) });
      return undefined;
    };
    await renderAt(() => <AttestSettingsContent />);
    fireEvent.change(screen.getByLabelText(t.substitute_for_label), {
      target: { value: "u1" },
    });
    fireEvent.change(screen.getByLabelText(t.substitute_label), {
      target: { value: "u2" },
    });
    fireEvent.change(screen.getByLabelText(t.substitute_from_label), {
      target: { value: "2026-12-20" },
    });
    fireEvent.change(screen.getByLabelText(t.substitute_to_label), {
      target: { value: "2027-01-06" },
    });
    fireEvent.click(screen.getByRole("button", { name: t.substitute_add }));
    await settle();
    expect(writes()).toEqual([
      {
        method: "POST",
        path: "/supplier-invoices/attest-policy/substitutes",
        body: {
          user_id: "u1",
          substitute_user_id: "u2",
          starts_on: "2026-12-20",
          ends_on: "2027-01-06",
        },
      },
    ]);
    expect(
      screen.getByText(
        fill(t.substitute_row, { substitute: "Bo", user: "Anna" }),
      ),
    ).toBeTruthy();
  });

  it("offers a retry when the policy could not be read", async () => {
    respond = (call) =>
      call.path === "/supplier-invoices/attest-policy"
        ? json({ error: { code: "X", message: "x" } }, 500)
        : undefined;
    await renderAt(() => <AttestSettingsContent />);
    respond = (call) =>
      call.path === "/supplier-invoices/attest-policy"
        ? json({ data: data() })
        : undefined;
    fireEvent.click(screen.getByRole("button", { name: sv.common.retry }));
    await settle();
    expect(screen.getByRole("switch", { name: t.enabled_label })).toBeTruthy();
  });
});

describe("BankPaymentsSettingsContent", () => {
  const t = sv.settings_bank_payments;
  const pv = sv.payments_verification;
  const availability = (over: Record<string, unknown> = {}) => ({
    available: true,
    reason: null,
    provider: "provider",
    signer_known: false,
    verification: {
      status: "unknown",
      valid_until: null,
      state: "not_started",
      link_expires_at: null,
      checked_at: null,
    },
    accounts: [
      {
        id: "a1",
        name: "Företagskonto",
        ledger_account: "1930",
        iban: "SE4550000000058398257466",
        bank_name: "SEB",
        payable: true,
        reason: null,
      },
      {
        id: "a2",
        name: "Valutakonto",
        ledger_account: "1931",
        iban: null,
        bank_name: null,
        payable: false,
        reason: "not_sek",
      },
    ],
    ...over,
  });
  const usage = {
    period: "2026-12",
    payments_sent: 3,
    accounts_used: 1,
    included_payments: 10,
    included_accounts: 1,
    extra_payments: 0,
    extra_accounts: 0,
  };

  it("shows the verification, this month's usage and the accounts a payment can leave from", async () => {
    respond = (call) => {
      if (call.path === "/payments/availability")
        return json({ data: availability() });
      if (call.path === "/payments/usage") return json({ data: usage });
      return undefined;
    };
    await renderAt(() => <BankPaymentsSettingsContent />);
    expect(screen.getByText(pv.state_not_started)).toBeTruthy();
    expect(
      screen.getByRole("button", { name: t.start_verification }),
    ).toBeTruthy();
    expect(screen.getAllByText("3 av 10 som ingår").length).toBe(1);
    expect(screen.getByText(t.account_payable)).toBeTruthy();
    expect(screen.getByText(t.account_reason_not_sek)).toBeTruthy();
    expect(screen.getByText("SE4550000000058398257466")).toBeTruthy();
  });

  it("says bank payments are part of the subscription when that is why they are off", async () => {
    respond = (call) =>
      call.path === "/payments/availability"
        ? json({
            data: availability({ available: false, reason: "subscription" }),
          })
        : undefined;
    await renderAt(() => <BankPaymentsSettingsContent />);
    expect(screen.queryByText(t.not_available, { exact: false })).toBeNull();
    expect(screen.queryByText(t.group_accounts)).toBeNull();
  });

  it("says they are not switched on, with the way to support, outside the sandbox", async () => {
    respond = (call) =>
      call.path === "/payments/availability"
        ? json({
            data: availability({ available: false, reason: "not_in_pilot" }),
          })
        : undefined;
    await renderAt(() => <BankPaymentsSettingsContent />);
    expect(screen.getByText(t.not_available, { exact: false })).toBeTruthy();
    expect(screen.getByText(t.not_available_support)).toBeTruthy();
  });

  it("shows the server's sentence for a refusal about the company, with nothing to retry", async () => {
    respond = (call) =>
      call.path === "/payments/availability"
        ? json(
            {
              error: {
                code: "FORBIDDEN",
                message: "Företaget saknar behörighet.",
                message_en: "No.",
              },
            },
            403,
          )
        : undefined;
    await renderAt(() => <BankPaymentsSettingsContent />);
    expect(screen.queryByText(t.availability_load_failed)).toBeNull();
    expect(screen.queryByRole("button", { name: sv.common.retry })).toBeNull();
  });

  it("offers a retry when the availability read failed, and reads again", async () => {
    respond = (call) =>
      call.path === "/payments/availability"
        ? json({ error: { code: "X", message: "x" } }, 503)
        : undefined;
    await renderAt(() => <BankPaymentsSettingsContent />);
    expect(screen.getByText(t.availability_load_failed)).toBeTruthy();
    respond = (call) => {
      if (call.path === "/payments/availability")
        return json({ data: availability() });
      if (call.path === "/payments/usage") return json({ data: usage });
      return undefined;
    };
    fireEvent.click(screen.getByRole("button", { name: sv.common.retry }));
    await settle();
    expect(
      calls.filter((c) => c.path === "/payments/availability"),
    ).toHaveLength(2);
    expect(screen.getByText(t.account_payable)).toBeTruthy();
  });

  it("starts the verification in a new tab and says so", async () => {
    const open = vi.fn();
    vi.stubGlobal("open", open);
    respond = (call) => {
      if (call.path === "/payments/availability")
        return json({ data: availability() });
      if (call.path === "/payments/usage") return json({ data: usage });
      if (call.path === "/payments/verification" && call.method === "POST")
        return json({
          data: {
            url: "https://provider.example/form",
            expires_at: "2026-12-09T12:00:00Z",
            state: "form_open",
          },
        });
      return undefined;
    };
    await renderAt(() => <BankPaymentsSettingsContent />);
    fireEvent.click(screen.getByRole("button", { name: t.start_verification }));
    await settle();
    expect(writes()).toEqual([
      {
        method: "POST",
        path: "/payments/verification",
        body: { handoff: false },
      },
    ]);
    expect(open).toHaveBeenCalledWith(
      "https://provider.example/form",
      "_blank",
      "noopener,noreferrer",
    );
    expect(toastMock).toHaveBeenCalledWith({
      title: t.verification_started_title,
      description: t.verification_started,
    });
  });

  it("keeps the last answer and says why in the row when Uppdatera fails", async () => {
    respond = (call) => {
      if (call.path === "/payments/availability")
        return json({ data: availability() });
      if (call.path === "/payments/usage") return json({ data: usage });
      if (call.path === "/payments/verification")
        return json(
          {
            error: {
              code: "PROVIDER",
              message: "Leverantören svarar inte.",
              message_en: "No answer.",
            },
          },
          502,
        );
      return undefined;
    };
    await renderAt(() => <BankPaymentsSettingsContent />);
    fireEvent.click(screen.getByRole("button", { name: t.refresh }));
    await settle();
    expect(calls.some((c) => c.path === "/payments/verification")).toBe(true);
    expect(screen.getByRole("alert").textContent).toContain(
      t.refresh_failed.replace(" {reason}", ""),
    );
    expect(screen.getByText(pv.state_not_started)).toBeTruthy();
  });
});
