// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  createBrowserHistory,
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
  waitFor,
} from "@testing-library/react";
import { type ReactNode, Suspense } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  type CompanyContextValue,
  CompanyProvider,
} from "@/contexts/CompanyContext";
import { forgetLedgerSuggestions } from "@/lib/cash-accounts/ledger-suggestion-client";
import type { LedgerSuggestionView } from "@/lib/cash-accounts/ledger-suggestion-view";
import { getSettingsPanel } from "@/lib/extensions/settings-panel-registry";
import sv from "@/messages/sv.json";
import type { BankConnection } from "@/types";
import { AccountPickerDialog } from "./AccountPickerDialog";
import { BankConnectionStatus } from "./BankConnectionStatus";
import { BankSelector } from "./BankSelector";
import { BankSyncProgressDialog } from "./BankSyncProgressDialog";

/**
 * banking.web.07 (Accounted had no test for these five components): the settings panel through the registry's lazy
 * entry (it used to be a throwing stub), its reads over the API that replaced supabase-js, the OAuth callback's
 * ?select_accounts= hand-off, the account picker's save and lookback default, the progress dialog's work counts, the
 * bank list and a connection row's one primary action. banking.delta.07 adds what the five components gained at the
 * new pin: the closed-to-new line, the paused rows, the banks connected elsewhere, the outcome sentences of a sync and
 * the preselected ledger account.
 */

const toastMock = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast: toastMock }),
  toast: toastMock,
}));

// banking.web.09's hooks (stubs until it lands): what the server answers about the switch and about Open Payments.
const campaign = vi.hoisted(() => ({ progress: null as unknown }));
vi.mock("@/components/bank-feed/use-bank-switch-campaign", () => ({
  useBankSwitchCampaign: () => ({
    loaded: true,
    progress: campaign.progress,
    deadline: null,
    refresh: () => {},
  }),
}));
const openPayments = vi.hoisted(() => ({ status: "unavailable" }));
vi.mock("@/components/bank-feed/use-open-payments-availability", () => ({
  useOpenPaymentsAvailability: () => ({
    status: openPayments.status,
    banks: null,
    refresh: () => {},
  }),
}));

const COMPANY: CompanyContextValue = {
  company: { id: "c1", name: "Acme AB", entity_type: "aktiebolag" },
  role: "owner",
  companies: [
    { company: { id: "c1", name: "Acme AB" }, role: "owner" },
    { company: { id: "c2", name: "Syster AB" }, role: "owner" },
  ] as CompanyContextValue["companies"],
  isTeamMember: false,
  team: null,
  isSandbox: false,
  capabilities: ["bank_sync"],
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

function connection(overrides: Partial<BankConnection> = {}): BankConnection {
  return {
    id: "bc1",
    user_id: "u1",
    company_id: "c1",
    bank_name: "SEB",
    provider: "enable-banking-se",
    session_id: "s1",
    authorization_id: null,
    accounts_data: [],
    status: "active",
    psu_type: "business",
    consent_expires: "2099-01-01T00:00:00Z",
    last_synced_at: new Date().toISOString(),
    error_message: null,
    initial_sync_completed_at: null,
    initial_sync_requested_from: null,
    initial_sync_returned_min_date: null,
    initial_sync_returned_max_date: null,
    initial_sync_lookback_days: null,
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    ...overrides,
  };
}

interface Call {
  method: string;
  path: string;
  body: unknown;
}
const calls: Call[] = [];
let company = COMPANY;
let respond: (call: Call) => Response | undefined = () => undefined;

beforeEach(() => {
  calls.length = 0;
  toastMock.mockReset();
  respond = () => undefined;
  company = COMPANY;
  campaign.progress = null;
  openPayments.status = "unavailable";
  forgetLedgerSuggestions();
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
      const answer = respond(call);
      if (answer) return answer;
      if (call.path === "/extensions/ext/enable-banking/banks")
        return json({ banks: [], sandbox: false });
      if (call.path === "/extensions/ext/enable-banking/reusable-sessions")
        return json({ sessions: [] });
      return json({ data: [] });
    }),
  );
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

async function renderAt(node: () => ReactNode, url = "/settings/banking") {
  // The panel and the bank list read and strip their params off window.location, as in Accounted: a browser history.
  window.history.replaceState(null, "", url);
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const router = createRouter({
    routeTree: createRootRoute({
      component: () => (
        <QueryClientProvider client={queryClient}>
          <IntlProvider locale="sv" messages={sv} onError={() => {}}>
            <CompanyProvider value={company}>
              <Suspense>{node()}</Suspense>
            </CompanyProvider>
          </IntlProvider>
        </QueryClientProvider>
      ),
    }),
    history: createBrowserHistory(),
  });
  render(<RouterProvider router={router} />);
  await act(() => router.load());
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
  return router;
}

const Panel = getSettingsPanel("enable-banking");

describe("BankingSettingsPanel", () => {
  it("is the registry's enable-banking panel and lists the company's connections from GET /bank-connections", async () => {
    expect(Panel).not.toBeNull();
    if (!Panel) return;
    respond = (c) =>
      c.path === "/bank-connections"
        ? json({ data: [connection({ bank_name: "Nordea" })] })
        : undefined;
    await renderAt(() => <Panel />);
    expect(await screen.findByText("Nordea")).toBeTruthy();
    expect(screen.getByText("Dina bankkopplingar")).toBeTruthy();
    // With a connection, connect-new collapses behind one button.
    expect(
      screen.getByRole("button", { name: "Anslut en bank till" }),
    ).toBeTruthy();
    const paths = calls.map((c) => c.path);
    expect(paths).toContain("/bank-connections/user-companies");
    expect(paths).toContain("/extensions/ext/enable-banking/reusable-sessions");
  });

  it("shows the recoverable error when the first load fails, not an empty panel", async () => {
    if (!Panel) return;
    respond = (c) =>
      c.path === "/bank-connections"
        ? json({ error: "permission denied" }, 500)
        : undefined;
    await renderAt(() => <Panel />);
    expect(
      await screen.findByText("Kunde inte ladda bankanslutningar"),
    ).toBeTruthy();
    expect(screen.getByRole("button", { name: "Försök igen" })).toBeTruthy();
  });

  it("names the other company when the callback's connection belongs to it, and drops ?select_accounts=", async () => {
    if (!Panel) return;
    respond = (c) =>
      c.path === "/bank-connections/bc9/company"
        ? json({ company_id: "c2" })
        : undefined;
    const router = await renderAt(
      () => <Panel />,
      "/settings/banking?select_accounts=bc9",
    );
    expect(
      await screen.findByText(/Bankanslutningen slutfördes för Syster AB/),
    ).toBeTruthy();
    expect(router.state.location.searchStr).toBe("");
  });

  it("opens the account picker for the callback's own pending_selection connection", async () => {
    if (!Panel) return;
    respond = (c) =>
      c.path === "/bank-connections"
        ? json({
            data: [
              connection({
                status: "pending_selection",
                accounts_data: [
                  {
                    uid: "a1",
                    iban: "SE1234",
                    name: "Företagskonto",
                    currency: "SEK",
                    balance: null,
                  },
                ],
              }),
            ],
          })
        : undefined;
    await renderAt(() => <Panel />, "/settings/banking?select_accounts=bc1");
    expect(await screen.findByText(/Välj konton att synka:/)).toBeTruthy();
    expect(screen.getByText("Företagskonto")).toBeTruthy();
  });
});

describe("AccountPickerDialog", () => {
  const accounts = [
    { uid: "a1", iban: "SE11", name: "Huvudkonto", currency: "SEK" },
    { uid: "a2", iban: "SE22", name: "Sparkonto", currency: "SEK" },
    { uid: "m1", name: "SVEA_MQ_Debit_B2B", currency: "SEK" },
  ];

  it("suggests 1930 to one SEK account only and blocks a save that leaves a picked account without a ledger", async () => {
    await renderAt(() => (
      <AccountPickerDialog
        open
        onOpenChange={() => {}}
        connectionId="bc1"
        bankName="Svea"
        accounts={accounts}
        isInitialSelection={false}
        onSaved={() => {}}
      />
    ));
    // The mirror card account is a line, never a row.
    expect(
      screen.getByText(/Kortkontot SVEA_MQ_Debit_B2B hämtas inte/),
    ).toBeTruthy();
    expect(screen.getByText("2 av 2 valda")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Spara val" }));
    expect(toastMock).toHaveBeenCalledWith({
      title: "Välj bokföringskonto",
      description: "Saknar bokföringskonto för: Sparkonto",
      variant: "destructive",
    });
    expect(
      calls.some((c) => c.path === "/extensions/ext/enable-banking/accounts"),
    ).toBe(false);
  });

  it("saves the picks with the 90-day first-connect lookback over PATCH /extensions/ext/enable-banking/accounts", async () => {
    respond = (c) =>
      c.path === "/extensions/ext/enable-banking/accounts"
        ? json({
            initial_sync: {
              imported: 0,
              duplicates: 0,
              requested_from: "2026-01-01",
              returned_min_date: null,
              returned_max_date: null,
            },
          })
        : c.path === "/bank-connections/bc1/latest-import"
          ? json({ date: null })
          : c.path === "/bank-connections/booked-coverage"
            ? json({ last_booked_date: null, sie_coverage_start: null })
            : undefined;
    const onSaved = vi.fn();
    await renderAt(() => (
      <AccountPickerDialog
        open
        onOpenChange={() => {}}
        connectionId="bc1"
        bankName="Svea"
        accounts={[accounts[0], accounts[2]]}
        isInitialSelection
        onSaved={onSaved}
      />
    ));
    fireEvent.click(screen.getByRole("button", { name: "Spara val" }));
    await waitFor(() => expect(onSaved).toHaveBeenCalled());
    const save = calls.find(
      (c) => c.path === "/extensions/ext/enable-banking/accounts",
    );
    expect(save?.method).toBe("PATCH");
    expect(save?.body).toEqual({
      connection_id: "bc1",
      enabled_uids: ["a1"],
      account_mappings: [{ uid: "a1", ledger_account: "1930" }],
      initial_lookback_days: 90,
    });
    expect(await screen.findByText("Klart")).toBeTruthy();
  });

  it("defaults a renewal to gap-fill from the latest-import probe", async () => {
    respond = (c) =>
      c.path === "/bank-connections/bc1/latest-import"
        ? json({ date: "2026-03-10" })
        : c.path === "/bank-connections/booked-coverage"
          ? json({ last_booked_date: null, sie_coverage_start: null })
          : undefined;
    await renderAt(() => (
      <AccountPickerDialog
        open
        onOpenChange={() => {}}
        connectionId="bc1"
        bankName="SEB"
        accounts={[accounts[0]]}
        isInitialSelection
        onSaved={() => {}}
      />
    ));
    const gapFill = (await screen.findByDisplayValue(
      "gap-fill",
    )) as HTMLInputElement;
    await waitFor(() => expect(gapFill.checked).toBe(true));
    expect(
      screen.getByText(/Fortsätt där förra hämtningen slutade/),
    ).toBeTruthy();
  });

  it("names the migrator's SIE coverage start from GET /bank-connections/booked-coverage", async () => {
    respond = (c) =>
      c.path === "/bank-connections/booked-coverage"
        ? json({
            last_booked_date: "2026-02-28",
            sie_coverage_start: "2025-01-01",
          })
        : c.path === "/bank-connections/bc1/latest-import"
          ? json({ date: null })
          : undefined;
    await renderAt(() => (
      <AccountPickerDialog
        open
        onOpenChange={() => {}}
        connectionId="bc1"
        bankName="SEB"
        accounts={[accounts[0]]}
        isInitialSelection
        onSaved={() => {}}
      />
    ));
    expect(await screen.findByText("2025-01-01")).toBeTruthy();
    expect(screen.getByText(/Du har importerat bokföring/)).toBeTruthy();
  });
});

describe("BankSyncProgressDialog", () => {
  it("names the work waiting after the first sync from GET /worklist/counts", async () => {
    respond = (c) =>
      c.path === "/worklist/counts"
        ? json({
            data: { counts: { book_transaction: 7, suggested_match: 2 } },
          })
        : undefined;
    await renderAt(() => (
      <BankSyncProgressDialog
        open
        onOpenChange={() => {}}
        bankName="SEB"
        accounts={[]}
        state={{
          kind: "done",
          summary: {
            imported: 12,
            duplicates: 0,
            requested_from: "2026-01-01",
            returned_min_date: "2026-01-01",
            returned_max_date: "2026-03-01",
          },
        }}
      />
    ));
    expect(
      await screen.findByRole("link", { name: "Visa 7 att bokföra" }),
    ).toBeTruthy();
    expect(screen.getByText(/2 matchar fakturor/)).toBeTruthy();
  });
});

describe("BankSelector", () => {
  it("splits the popular Swedish banks from the rest and connects the clicked bank", async () => {
    respond = (c) =>
      c.path === "/extensions/ext/enable-banking/banks"
        ? json({
            banks: [
              { name: "SEB", country: "SE" },
              { name: "Lunar", country: "SE" },
            ],
            sandbox: false,
          })
        : undefined;
    const onConnect = vi.fn();
    await renderAt(() => <BankSelector onConnect={onConnect} />);
    expect(await screen.findByText("Populära banker")).toBeTruthy();
    expect(screen.getByText("Alla banker")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /Lunar/ }));
    expect(onConnect).toHaveBeenCalledWith({ name: "Lunar", country: "SE" });
  });

  it("says the load failed on a non-OK answer instead of 'no banks'", async () => {
    respond = (c) =>
      c.path === "/extensions/ext/enable-banking/banks"
        ? json({ error: "forbidden" }, 403)
        : undefined;
    await renderAt(() => <BankSelector onConnect={() => {}} />);
    expect((await screen.findByRole("alert")).textContent).toBe(
      "Kunde inte ladda banker",
    );
  });
});

describe("BankConnectionStatus", () => {
  it("offers the renewal as the one primary action of an expired connection", async () => {
    const onReconnect = vi.fn();
    const expired = connection({
      status: "expired",
      consent_expires: "2020-01-01T00:00:00Z",
    });
    await renderAt(() => (
      <BankConnectionStatus
        connection={expired}
        onSync={() => {}}
        onDisconnect={() => {}}
        onReconnect={onReconnect}
      />
    ));
    expect(screen.getByText("Utgånget samtycke")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Förnya samtycke" }));
    expect(onReconnect).toHaveBeenCalledWith(expired);
  });
});

const syncRoute = "/extensions/ext/enable-banking/sync";
const accountsRoute = "/extensions/ext/enable-banking/accounts";

/** The panel over these connection rows; `answer` for the other requests. */
async function renderPanel(
  rows: Array<BankConnection & { aggregator?: string }>,
  answer: (call: Call) => Response | undefined = () => undefined,
) {
  respond = (c) =>
    c.path === "/bank-connections" ? json({ data: rows }) : answer(c);
  await renderAt(() => (Panel ? <Panel /> : null));
}

describe("BankingSettingsPanel at the delta pin", () => {
  it("lists Enable Banking's connections only", async () => {
    await renderPanel([
      { ...connection({ bank_name: "Nordea" }), aggregator: "enable_banking" },
      {
        ...connection({ id: "bc2", bank_name: "Swedbank" }),
        aggregator: "open_payments",
      },
    ]);
    expect(await screen.findByText("Nordea")).toBeTruthy();
    expect(screen.queryByText("Swedbank")).toBeNull();
  });

  it("says where a bank goes once the campaign is on, and starts no login of its own", async () => {
    campaign.progress = {
      campaign: { on: true, deadline: null, days_left: 5, passed: false },
      company: null,
    };
    await renderPanel([
      connection({
        status: "expired",
        consent_expires: "2020-01-01T00:00:00Z",
      }),
    ]);
    expect(
      await screen.findByText(
        /Den tidigare kopplingen tar inte emot nya banker eller förnyelser\. Importera kontoutdrag som fil i stället\./,
      ),
    ).toBeTruthy();
    expect(
      screen
        .getByRole("link", { name: "Importera bankfil" })
        .getAttribute("href"),
    ).toBe("/import?mode=bank");
    expect(
      screen.queryByRole("button", { name: "Förnya samtycke" }),
    ).toBeNull();
    expect(
      screen.queryByRole("button", { name: "Anslut en bank till" }),
    ).toBeNull();
    expect(screen.queryByText("Anslut ny bank")).toBeNull();
  });

  it("names Koppla bank in the closed line where Open Payments is open to the company", async () => {
    campaign.progress = {
      campaign: { on: true, deadline: null, days_left: 5, passed: false },
      company: { pending: [] },
    };
    openPayments.status = "available";
    await renderPanel([connection()]);
    expect(
      await screen.findByText(
        /Koppla banken med Koppla bank under Ny bankkoppling ovan/,
      ),
    ).toBeTruthy();
  });

  it("pauses the rows of a company without the capability instead of telling it to sync", async () => {
    company = { ...COMPANY, capabilities: [] };
    await renderPanel([connection({ last_synced_at: "2026-01-01T00:00:00Z" })]);
    expect((await screen.findAllByText(/abonnemang/i)).length).toBeGreaterThan(
      0,
    );
    expect(screen.queryByText(/kör Synka/)).toBeNull();
  });

  it("locks the connect button for a read-only member", async () => {
    company = { ...COMPANY, role: "viewer" };
    await renderPanel([connection()]);
    const button = (await screen.findByRole("button", {
      name: "Anslut en bank till",
    })) as HTMLButtonElement;
    expect(button.disabled).toBe(true);
    expect(button.title).not.toBe("");
  });

  async function syncAnswering(body: unknown, status = 200) {
    await renderPanel([connection()], (c) =>
      c.path === syncRoute ? json(body, status) : undefined,
    );
    fireEvent.click(await screen.findByRole("button", { name: "Synka" }));
    await waitFor(() => expect(toastMock).toHaveBeenCalled());
    return toastMock.mock.calls[0][0] as { title: string; description: string };
  }

  it("says why a sync brought in nothing, with the file import beside it", async () => {
    const toast = await syncAnswering({
      imported: 0,
      duplicates: 0,
      not_booked: 2,
      other_currency: 0,
    });
    expect(toast.title).toBe("Synkronisering klar");
    expect(toast.description).toMatch(/^Banken skickade 2 transaktioner som/);
    expect(
      await screen.findByText(/Har du problem med bankanslutningen/),
    ).toBeTruthy();
  });

  it("never calls a sync the bank did not finish done", async () => {
    const toast = await syncAnswering({
      imported: 3,
      duplicates: 0,
      incomplete: true,
    });
    expect(toast.title).toBe("Synkroniseringen blev inte klar");
    expect(toast.description).toMatch(/lämnade inte ut alla sidor/);
  });

  it("names the rows set aside in another currency beside the ones that came in", async () => {
    const toast = await syncAnswering({
      imported: 3,
      duplicates: 0,
      other_currency: 1,
    });
    expect(toast.description).toMatch(
      /^3 nya transaktioner importerade\. Banken skickade 1 transaktion i en annan valuta/,
    );
  });
});

describe("AccountPickerDialog at the delta pin", () => {
  const account = {
    uid: "a1",
    iban: "SE11",
    name: "Plusgirokonto",
    currency: "SEK",
    ledger_account: "1940",
  };
  const suggestion: LedgerSuggestionView = {
    id: "move:cash-1>1920",
    kind: "move",
    accounts: [
      {
        cash_account_id: "cash-1",
        connection_id: "bc1",
        uid: "a1",
        label: "••4417",
        from_ledger: "1940",
        from_ledger_name: "Övriga bankkonton",
        to_ledger: "1920",
        to_ledger_name: "PlusGiro",
        basis: "voucher_hits",
        hits: 46,
        balance_date: null,
        booked_rows: 0,
      },
    ],
    selection: {
      connection_id: "bc1",
      enabled_uids: ["a1"],
      account_mappings: [{ uid: "a1", ledger_account: "1920" }],
    },
    one_click: true,
    two_connections: false,
  };

  function picker(props: { isInitialSelection?: boolean } = {}) {
    // One accounts identity across renders, as the panel hands it.
    const accounts = [account];
    return () => (
      <AccountPickerDialog
        open
        onOpenChange={() => {}}
        connectionId="bc1"
        bankName="Svea"
        accounts={accounts}
        isInitialSelection={props.isInitialSelection ?? false}
        onSaved={() => {}}
      />
    );
  }

  it("preselects the ledger account the books point at, and matches its transactions after the save", async () => {
    respond = (c) =>
      c.path === "/cash-accounts/ledger-suggestions"
        ? json({ data: { suggestions: [suggestion] } })
        : c.path === accountsRoute
          ? json({ success: true, enabled_count: 1, total_count: 1 })
          : c.path === "/reconciliation/bank/run"
            ? json({ data: { applied: 46, suggested: 2 } })
            : undefined;
    await renderAt(picker());
    expect(await screen.findByText(/förvalt/i)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Spara val" }));
    await waitFor(() =>
      expect(
        calls.find((c) => c.path === "/reconciliation/bank/run")?.body,
      ).toEqual({ account_number: "1920" }),
    );
    expect(calls.find((c) => c.path === accountsRoute)?.body).toMatchObject({
      account_mappings: [{ uid: "a1", ledger_account: "1920" }],
    });
    await waitFor(() => expect(toastMock).toHaveBeenCalledTimes(2));
  });

  it("keeps the stored ledger account, and matches nothing, without a suggestion", async () => {
    respond = (c) =>
      c.path === "/cash-accounts/ledger-suggestions"
        ? json({ error: "nej" }, 503)
        : c.path === accountsRoute
          ? json({ success: true, enabled_count: 1, total_count: 1 })
          : undefined;
    await renderAt(picker());
    fireEvent.click(screen.getByRole("button", { name: "Spara val" }));
    await waitFor(() => expect(toastMock).toHaveBeenCalledTimes(1));
    expect(calls.find((c) => c.path === accountsRoute)?.body).toMatchObject({
      account_mappings: [{ uid: "a1", ledger_account: "1940" }],
    });
    expect(calls.some((c) => c.path === "/reconciliation/bank/run")).toBe(
      false,
    );
  });

  it("says the bank did not hand out the whole history when the first import stays owed", async () => {
    respond = (c) =>
      c.path === accountsRoute
        ? json({
            success: true,
            enabled_count: 1,
            total_count: 1,
            initial_sync_error: "initial_sync_incomplete",
          })
        : undefined;
    await renderAt(picker({ isInitialSelection: true }));
    fireEvent.click(screen.getByRole("button", { name: "Spara val" }));
    expect(
      await screen.findByText(/banken lämnade inte ut hela historiken/),
    ).toBeTruthy();
  });

  it("shows a refused save's own sentence, from the envelope as from a plain error", async () => {
    const sentence =
      "Bokföringskonto 1920 används redan av bankkontot Sparkonto.";
    respond = (c) =>
      c.path === accountsRoute
        ? json({ error: { code: "CONFLICT", message: sentence } }, 409)
        : undefined;
    await renderAt(picker());
    fireEvent.click(screen.getByRole("button", { name: "Spara val" }));
    expect((await screen.findByRole("alert")).textContent).toBe(
      `Kontovalet sparades inte: ${sentence}`,
    );
  });
});

describe("BankSyncProgressDialog at the delta pin", () => {
  it("gives an answer with no booked entry its own sentence, not 'kortare historik'", async () => {
    await renderAt(() => (
      <BankSyncProgressDialog
        open
        onOpenChange={() => {}}
        bankName="SEB"
        accounts={[]}
        state={{
          kind: "done",
          summary: {
            imported: 0,
            duplicates: 0,
            requested_from: "2026-01-01",
            returned_min_date: null,
            returned_max_date: null,
            not_booked: 1,
          },
        }}
      />
    ));
    expect(
      await screen.findByText(/Banken skickade 1 transaktion som/),
    ).toBeTruthy();
    expect(
      screen.getByRole("link", { name: "Till bankfilsimporten" }),
    ).toBeTruthy();
    expect(screen.queryByText(/kortare historik än begärt/)).toBeNull();
  });
});

describe("BankSelector at the delta pin", () => {
  it("offers the banks the door takes and says where a searched bank it leaves out is connected", async () => {
    respond = (c) =>
      c.path === "/extensions/ext/enable-banking/banks"
        ? json({
            banks: [
              { name: "SEB", country: "SE" },
              { name: "Wise", country: "SE" },
            ],
            sandbox: false,
          })
        : undefined;
    await renderAt(() => (
      <BankSelector onConnect={() => {}} offered={(b) => b.name === "Wise"} />
    ));
    expect(await screen.findByRole("button", { name: /Wise/ })).toBeTruthy();
    expect(screen.queryByRole("button", { name: /SEB/ })).toBeNull();
    fireEvent.change(screen.getByLabelText("Sök efter din bank"), {
      target: { value: "seb" },
    });
    expect(
      screen.getByText(
        "SEB kopplar du med Koppla bank under Ny bankkoppling ovan.",
      ),
    ).toBeTruthy();
    expect(screen.queryByText("Försök med ett annat sökord")).toBeNull();
  });
});
