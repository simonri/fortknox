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
  waitFor,
  within,
} from "@testing-library/react";
import type { ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  type CompanyContextValue,
  CompanyProvider,
} from "@/contexts/CompanyContext";
import sv from "@/messages/sv.json";
import { BankConnectDialog } from "./BankConnectDialog";
import { BankList } from "./BankList";
import { OpenPaymentsBankSection } from "./OpenPaymentsBankSection";
import type { OpenPaymentsBank } from "./open-payments-client";
import { SignatoryConnectPage } from "./SignatoryConnectPage";
import {
  SignatoryLinkDialog,
  useSignatoryLinkFlow,
} from "./SignatoryLinkDialog";
import { useBankConnectFlow } from "./use-bank-connect-flow";
import type { BankConnectionRow } from "./use-open-payments-connections";

/**
 * Fortknox-only cases (banking.web.08; no Accounted test renders these components): the Koppla banken dialog and the
 * signatory page around the shared flow, the bank list, the Open Payments connection rows with the ledger rows under
 * them, and the link to a firmatecknare, each against the API paths it calls.
 */

const toastMock = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast: toastMock }),
  toast: toastMock,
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
      json({ error: { code: "NOT_FOUND" } }, 404)
    );
  },
}));

const availability = vi.hoisted(() => ({ banks: null as unknown }));
vi.mock("./use-open-payments-availability", () => ({
  useOpenPaymentsAvailability: () => ({
    status: "available",
    banks: availability.banks,
    refresh: vi.fn(),
  }),
}));

const reference = vi.hoisted(() => ({
  cashAccounts: [] as unknown[],
  accounts: [] as unknown[],
}));
vi.mock("@/lib/reference-data/hooks", () => ({
  useCashAccounts: () => ({ cashAccounts: reference.cashAccounts }),
  useAccounts: () => ({ accounts: reference.accounts }),
}));

// The kit's SettingsSelect is a Radix select, which jsdom cannot open; it is driven as the native select whose props it
// takes.
vi.mock("@/components/settings/SettingsRows", async (importOriginal) => ({
  ...(await importOriginal<
    typeof import("@/components/settings/SettingsRows")
  >()),
  SettingsSelect: (props: React.SelectHTMLAttributes<HTMLSelectElement>) => (
    <select {...props} />
  ),
}));

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function bank(
  bic: string,
  name: string,
  over: Partial<OpenPaymentsBank> = {},
): OpenPaymentsBank {
  return {
    bic,
    name,
    logo_url: null,
    decoupled: true,
    redirect: false,
    reached: true,
    ...over,
  };
}
const BANKS = [
  bank("ESSESESS", "SEB"),
  bank("HANDSESS", "Handelsbanken", { decoupled: false, redirect: true }),
  bank("NOSUSESS", "Okänd Bank", { decoupled: false, redirect: false }),
];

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

async function renderAt(
  Node: () => ReactNode,
  url = "/",
  role: CompanyContextValue["role"] = "owner",
) {
  const router = createRouter({
    routeTree: createRootRoute({
      component: () => (
        <QueryClientProvider
          client={
            new QueryClient({ defaultOptions: { queries: { retry: false } } })
          }
        >
          <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
            <CompanyProvider value={{ ...COMPANY, role }}>
              <Node />
            </CompanyProvider>
          </IntlProvider>
        </QueryClientProvider>
      ),
    }),
    history: createMemoryHistory({ initialEntries: [url] }),
  });
  render(<RouterProvider router={router} />);
  await act(() => router.load());
}

const button = (name: string) => screen.findByRole("button", { name });

beforeEach(() => {
  calls = [];
  answers = {};
  availability.banks = BANKS;
  reference.cashAccounts = [];
  reference.accounts = [];
});
afterEach(() => {
  cleanup();
  toastMock.mockReset();
});

describe("BankList", () => {
  it("offers a bank that signs here or on its own page, and lists one it cannot reach without offering it", async () => {
    const onPick = vi.fn();
    await renderAt(() => (
      <BankList banks={BANKS} selectedBic="ESSESESS" onPick={onPick} />
    ));
    const option = (name: RegExp) => screen.getByRole("option", { name });
    expect(option(/SEB/).getAttribute("aria-selected")).toBe("true");
    expect(option(/Handelsbanken/).textContent).toContain(
      sv.bank_connect.bank_redirect_only,
    );
    const unreachable = option(/Okänd Bank/);
    expect(unreachable.getAttribute("aria-disabled")).toBe("true");
    fireEvent.click(unreachable);
    expect(onPick).not.toHaveBeenCalled();
    fireEvent.click(option(/Handelsbanken/));
    expect(onPick).toHaveBeenCalledExactlyOnceWith(BANKS[1]);
  });

  it("narrows to the search and says when nothing matches", async () => {
    await renderAt(() => (
      <BankList banks={BANKS} selectedBic={null} onPick={vi.fn()} />
    ));
    const search = screen.getByRole("searchbox");
    fireEvent.change(search, { target: { value: "handels" } });
    expect(screen.getAllByRole("option")).toHaveLength(1);
    fireEvent.change(search, { target: { value: "finns inte" } });
    expect(screen.getByText(sv.bank_connect.bank_no_matches)).toBeTruthy();
  });
});

describe("BankConnectDialog", () => {
  function Surface() {
    const flow = useBankConnectFlow("banking");
    return (
      <>
        <button type="button" onClick={() => flow.open("new")}>
          open
        </button>
        <BankConnectDialog flow={flow} />
      </>
    );
  }

  it("opens at the bank step with the step count and closes at once when nothing is in flight", async () => {
    await renderAt(Surface);
    expect(screen.queryByRole("dialog")).toBeNull();
    fireEvent.click(await button("open"));
    const dialog = await screen.findByRole("dialog");
    expect(
      within(dialog).getByRole("heading", { name: sv.bank_connect.title_new }),
    ).toBeTruthy();
    expect(within(dialog).getByText(/^Steg 1 av \d$/)).toBeTruthy();
    fireEvent.click(
      within(dialog).getByRole("button", { name: sv.bank_connect.cancel }),
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  it("continues to the picked bank's BankID and asks before leaving it", async () => {
    answers["GET /bank/open-payments/banks/ESSESESS"] = () =>
      json({
        data: {
          bic: "ESSESESS",
          name: "SEB",
          decoupled: true,
          redirect: false,
          affiliates: [],
          transaction_history_max_days: null,
          extended_transaction_history_max_days: null,
        },
      });
    await renderAt(Surface);
    fireEvent.click(await button("open"));
    fireEvent.click(await screen.findByRole("option", { name: /SEB/ }));
    const next = (await button(sv.bank_connect.continue)) as HTMLButtonElement;
    await waitFor(() => expect(next.disabled).toBe(false));
    fireEvent.click(next);
    expect(
      await screen.findByRole("heading", {
        name: sv.bank_connect.title_bankid.replace("{bank}", "SEB"),
      }),
    ).toBeTruthy();
    fireEvent.click(await button(sv.bank_connect.cancel));
    expect(await screen.findByText(sv.bank_connect.abort_title)).toBeTruthy();
  });
});

describe("OpenPaymentsBankSection", () => {
  const connection = (
    over: Partial<BankConnectionRow> = {},
  ): BankConnectionRow => ({
    id: "conn-1",
    bank_name: "SEB",
    provider: "open_payments",
    status: "active",
    consent_expires: new Date(Date.now() + 90 * 86_400_000).toISOString(),
    kind: "open_payments",
    ...over,
  });
  const open = vi.fn();
  const onChanged = vi.fn();
  const flow = { session: null, isOpen: false, open, close: vi.fn() };
  const section =
    (rows: BankConnectionRow[], canConnect = true) =>
    () => (
      <OpenPaymentsBankSection
        flow={flow}
        connections={rows}
        onChanged={onChanged}
        canConnect={canConnect}
      />
    );
  beforeEach(() => {
    open.mockReset();
    onChanged.mockReset();
  });

  it("starts a new connection, and renews a connection with its bank and id", async () => {
    await renderAt(section([connection()]));
    fireEvent.click(await button(sv.settings_banking.op_connect_button));
    expect(open).toHaveBeenLastCalledWith("new");
    fireEvent.click(await button(sv.settings_connections.renew));
    expect(open).toHaveBeenLastCalledWith("renew", {
      bank: { bic: "", name: "SEB" },
      replaceConnectionId: "conn-1",
    });
  });

  it("offers the account choice instead of a renewal while the accounts were never chosen", async () => {
    await renderAt(section([connection({ status: "pending_selection" })]));
    expect(
      screen.getByText(sv.settings_connections.op_choose_accounts).className,
    ).toContain("text-attn");
    expect(
      screen.queryByRole("button", { name: sv.settings_connections.renew }),
    ).toBeNull();
    fireEvent.click(await button(sv.settings_connections.choose_accounts));
    expect(open).toHaveBeenLastCalledWith("resume", { connectionId: "conn-1" });
  });

  it("keeps the rows but no way to connect or renew where the door is closed", async () => {
    await renderAt(section([connection({ status: "error" })], false));
    expect(screen.getByText(sv.settings_connections.sync_failed)).toBeTruthy();
    expect(
      screen.queryByRole("button", {
        name: sv.settings_banking.op_connect_button,
      }),
    ).toBeNull();
    expect(
      screen.queryByRole("button", { name: sv.settings_connections.renew }),
    ).toBeNull();
    expect(await button(sv.settings_connections.more_actions)).toBeTruthy();
  });

  it("disconnects behind the menu and a confirmation", async () => {
    answers["DELETE /bank/open-payments/connections/conn-1"] = () =>
      json({ data: {} });
    await renderAt(section([connection()]));
    fireEvent.keyDown(await button(sv.settings_connections.more_actions), {
      key: "Enter",
    });
    fireEvent.click(
      await screen.findByRole("menuitem", {
        name: sv.settings_connections.disconnect,
      }),
    );
    expect(onChanged).not.toHaveBeenCalled();
    fireEvent.click(await button(sv.settings_connections.disconnect_confirm));
    await waitFor(() => expect(onChanged).toHaveBeenCalledOnce());
    expect(calls).toContainEqual({
      path: "/bank/open-payments/connections/conn-1",
      method: "DELETE",
      body: null,
    });
    expect(toastMock).toHaveBeenCalledWith({
      title: sv.settings_connections.disconnected_title,
    });
  });

  describe("the ledger rows under an active connection", () => {
    const LEDGERS = "/bank/connections/conn-1/ledgers";
    const label = sv.bank_ledger_change.select_label.replace(
      "{account}",
      "Företagskonto ••4308",
    );
    beforeEach(() => {
      reference.cashAccounts = [
        {
          id: "ca-1",
          bank_connection_id: "conn-1",
          external_uid: "uid-1",
          enabled: true,
          name: "Företagskonto",
          iban: "SE00 0000 4308",
          currency: "SEK",
          ledger_account: "1930",
        },
      ];
      reference.accounts = [
        { account_number: "1920", account_name: "PlusGiro" },
        { account_number: "1930", account_name: "Företagskonto" },
        { account_number: "4010", account_name: "Inköp" },
      ];
    });

    it("previews the change, says what stays and applies it on confirm", async () => {
      const move = {
        uid: "uid-1",
        name: "Företagskonto",
        iban_last4: "4308",
        currency: "SEK",
        cash_account_id: "ca-1",
        from_ledger: "1930",
        to_ledger: "1920",
        booked_rows: 2,
        unbooked_rows: 1,
        swapped: false,
      };
      answers[`PATCH ${LEDGERS}?dry_run=true`] = () =>
        json({ data: { moves: [move] } });
      answers[`PATCH ${LEDGERS}`] = () => json({ data: { moves: [move] } });
      await renderAt(section([connection()]));
      const select = screen.getByLabelText(label) as HTMLSelectElement;
      expect([...select.options].map((o) => o.value)).toEqual(["1920", "1930"]);
      fireEvent.change(select, { target: { value: "1920" } });
      expect(
        await screen.findByText(
          /2 banktransaktioner är redan bokförda på 1930/,
        ),
      ).toBeTruthy();
      expect(calls.map((c) => c.path)).not.toContain(LEDGERS);
      fireEvent.click(
        await button(sv.bank_ledger_change.action.replace("{to}", "1920")),
      );
      await waitFor(() =>
        expect(calls).toContainEqual({
          path: LEDGERS,
          method: "PATCH",
          body: { accounts: [{ uid: "uid-1", ledger_account: "1920" }] },
        }),
      );
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    });

    it("shows the server's sentence when the change is refused, with nothing to confirm", async () => {
      answers[`PATCH ${LEDGERS}?dry_run=true`] = () =>
        json({ error: { message: "1920 används av ett annat konto." } }, 409);
      await renderAt(section([connection()]));
      fireEvent.change(screen.getByLabelText(label), {
        target: { value: "1920" },
      });
      expect(
        await screen.findByText("1920 används av ett annat konto."),
      ).toBeTruthy();
      expect(
        screen.getByText(sv.bank_ledger_change.refused_title),
      ).toBeTruthy();
      expect(
        screen.queryByRole("button", {
          name: sv.bank_ledger_change.action.replace("{to}", "1920"),
        }),
      ).toBeNull();
    });

    it("is a disabled field for a viewer", async () => {
      await renderAt(section([connection()]), "/", "viewer");
      expect((screen.getByLabelText(label) as HTMLSelectElement).disabled).toBe(
        true,
      );
    });
  });
});

describe("SignatoryLinkDialog", () => {
  function Surface() {
    const flow = useSignatoryLinkFlow();
    return (
      <>
        <button
          type="button"
          onClick={() =>
            flow.open({
              bank: { bic: "ESSESESS", name: "SEB" },
              replaceConnectionId: "conn-1",
            })
          }
        >
          open
        </button>
        <SignatoryLinkDialog flow={flow} />
      </>
    );
  }
  const INVITES = "POST /bank/open-payments/invites";
  const invite = (email_sent: boolean) =>
    json({
      data: {
        url: "https://app.example/koppla/tok",
        expires_at: "2027-01-01T00:00:00Z",
        email_sent,
      },
    });

  it("sends the link for the bank and connection it was opened with, and says when the mail did not go", async () => {
    answers[INVITES] = () => invite(false);
    await renderAt(Surface);
    fireEvent.click(await button("open"));
    fireEvent.change(
      screen.getByPlaceholderText(sv.bank_connect_invite.email_placeholder),
      { target: { value: " anna@example.se " } },
    );
    fireEvent.click(await button(sv.bank_connect_invite.send));
    const url = (await screen.findByLabelText(
      sv.bank_connect_invite.link_label,
    )) as HTMLInputElement;
    expect(url.value).toBe("https://app.example/koppla/tok");
    expect(calls[0].body).toEqual({
      bic: "ESSESESS",
      replace_connection_id: "conn-1",
      offer_payments: true,
      recipient_email: "anna@example.se",
      bank_name: "SEB",
    });
    expect(screen.getByText(sv.bank_connect_invite.mail_not_sent)).toBeTruthy();
  });

  it("refuses a malformed address, creates without one, and shows a refusal", async () => {
    await renderAt(Surface);
    fireEvent.click(await button("open"));
    const email = screen.getByPlaceholderText(
      sv.bank_connect_invite.email_placeholder,
    );
    fireEvent.change(email, { target: { value: "anna" } });
    expect(
      ((await button(sv.bank_connect_invite.send)) as HTMLButtonElement)
        .disabled,
    ).toBe(true);
    fireEvent.change(email, { target: { value: "" } });
    answers[INVITES] = () => json(null, 500);
    fireEvent.click(await button(sv.bank_connect_invite.create_link));
    expect(
      await screen.findByText(sv.bank_connect_invite.create_failed),
    ).toBeTruthy();
    expect(calls[0].body).toMatchObject({ recipient_email: null });
  });
});

describe("SignatoryConnectPage", () => {
  const page = (over: { bic?: string | null } = {}) => (
    <SignatoryConnectPage
      token="tok"
      companyName="Bolaget AB"
      requester="Byrån"
      soleTrader={false}
      mode="new"
      bic={null}
      replace={null}
      offerPayments={false}
      {...over}
    />
  );
  beforeEach(() => {
    answers["GET /koppla/tok/banks"] = () =>
      json({ data: { available: true, banks: BANKS } });
  });

  it("names the company and who asked, lists the link's banks and ends on Avbryt", async () => {
    await renderAt(() => page());
    expect(screen.getByText("Bolaget AB")).toBeTruthy();
    expect(
      screen.getByText(sv.koppla.requested_by.replace("{requester}", "Byrån")),
    ).toBeTruthy();
    expect(await screen.findByRole("option", { name: /SEB/ })).toBeTruthy();
    fireEvent.click(await button(sv.bank_connect.cancel));
    expect(await screen.findByText(sv.koppla.cancelled_title)).toBeTruthy();
  });

  it("starts at the bank the link names once the list gives it its name", async () => {
    await renderAt(() => page({ bic: "essesess" }));
    expect(
      (await screen.findByRole("option", { name: /SEB/ })).getAttribute(
        "aria-selected",
      ),
    ).toBe("true");
    expect(calls.map((c) => c.path)).toContain("/koppla/tok/banks/ESSESESS");
  });

  it("asks for the banks again after they failed", async () => {
    answers["GET /koppla/tok/banks"] = () => json(null, 503);
    await renderAt(() => page());
    expect(
      await screen.findByText(sv.bank_connect.bank_load_failed_title),
    ).toBeTruthy();
    answers["GET /koppla/tok/banks"] = () =>
      json({ data: { available: true, banks: BANKS } });
    fireEvent.click(screen.getByRole("button", { name: /Försök igen/ }));
    expect(await screen.findByRole("option", { name: /SEB/ })).toBeTruthy();
  });
});
