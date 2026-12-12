// @vitest-environment jsdom
import { focusManager, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import type { ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { ReconciliationAccount } from "@/lib/reconciliation/schemas";
import sv from "@/messages/sv.json";
import { makeQueryClient } from "@/providers/react-query";
import AccountsOverview from "./AccountsOverview";

const apiFetch = vi.hoisted(() => vi.fn());

vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
const router = vi.hoisted(() => ({ push: vi.fn() }));
vi.mock("@/lib/navigation/app-router", () => ({ useAppRouter: () => router }));
vi.mock("@/lib/hooks/use-can-write", () => ({
  useCanWrite: () => ({ canWrite: true }),
}));
vi.mock("@/components/auth/HrefLink", () => ({
  Link: ({ href, children }: { href: string; children: ReactNode }) => (
    <a href={href}>{children}</a>
  ),
}));

function renderWith(queryClient = makeQueryClient(), autorun = false) {
  render(
    <QueryClientProvider client={queryClient}>
      <IntlProvider locale="sv" messages={sv} onError={() => {}}>
        <AccountsOverview autorun={autorun} />
      </IntlProvider>
    </QueryClientProvider>,
  );
  return queryClient;
}

const BANK_ID = "0b4c5f1e-6d2a-4c8e-9f3b-1a2b3c4d5e6f";

function account(
  over: Partial<ReconciliationAccount> &
    Pick<ReconciliationAccount, "kind" | "account_key">,
): ReconciliationAccount {
  return {
    account_number: "1930",
    name: "Företagskonto",
    currency: "SEK",
    logo_url: null,
    source: { type: "psd2", synced_at: "2026-03-02T08:00:00Z", stale: false },
    status: {
      state: "open",
      as_of: "2026-03-03T08:00:00Z",
      unexplained_difference: 125.5,
      open_counts: { proposed: 1, unmatched_external: 2, unmatched_ledger: 0 },
    },
    superseded_by: null,
    signed_off_through: null,
    balance: 10500,
    balance_at: "2026-03-01T08:00:00Z",
    ...over,
  };
}

function serve(accounts: ReconciliationAccount[]) {
  apiFetch.mockImplementation(
    async () =>
      new Response(JSON.stringify({ data: { accounts } }), { status: 200 }),
  );
}

afterEach(() => {
  cleanup();
  apiFetch.mockReset();
  router.push.mockReset();
});

// The app's own client (makeQueryClient): its defaults retry a status-less Error, never refetch on focus and
// keep data fresh for 30 s; the query spells out SWR's defaults over them.
describe("AccountsOverview on the app's QueryClient", () => {
  it("shows load_failed on the first failed read, without retrying", async () => {
    apiFetch.mockImplementation(
      async () => new Response("{}", { status: 404 }),
    );
    renderWith();

    expect(await screen.findByText("Kontona kunde inte hämtas.")).toBeTruthy();
    expect(apiFetch).toHaveBeenCalledTimes(1);
  });

  it("reads again on window focus and on a remount, as SWR revalidated", async () => {
    apiFetch.mockImplementation(
      async () =>
        new Response(JSON.stringify({ data: { accounts: [] } }), {
          status: 200,
        }),
    );
    const queryClient = renderWith();
    expect(await screen.findByText(/Inga konton kopplade än/)).toBeTruthy();
    expect(apiFetch).toHaveBeenCalledTimes(1);

    act(() => {
      focusManager.setFocused(false);
      focusManager.setFocused(true);
    });
    await waitFor(() => expect(apiFetch).toHaveBeenCalledTimes(2));
    focusManager.setFocused(undefined);

    cleanup();
    renderWith(queryClient);
    await waitFor(() => expect(apiFetch).toHaveBeenCalledTimes(3));
  });
});

describe("AccountsOverview rows (the merged Konton list)", () => {
  it("lists a fed account with its last read, open rows, unexplained and the reported balance; the row opens its reconciliation", async () => {
    serve([account({ kind: "bank", account_key: `bank:${BANK_ID}` })]);
    renderWith();

    const name = await screen.findByText("Företagskonto");
    const href = `/reconciliation?account=bank%3A${BANK_ID}`;
    expect(name.closest("a")?.getAttribute("href")).toBe(href);
    expect(screen.getByText("3 rader")).toBeTruthy();
    expect(screen.getByText("aldrig")).toBeTruthy();
    // The balance the bank reported, not a ledger balance.
    const row = name.closest("tr") as HTMLTableRowElement;
    expect(row.textContent).toMatch(/10\s?500/);
    expect(row.textContent).toMatch(/125,50/);
    fireEvent.click(row);
    expect(router.push).toHaveBeenCalledWith(href);
    // A bank row carries "Ta bort konto" behind its menu.
    expect(
      screen.getByRole("button", { name: "Fler val för Företagskonto" }),
    ).toBeTruthy();
    expect(screen.getByText("Bokslutsbilagor").getAttribute("href")).toBe(
      "/reports/bokslutsbilagor",
    );
  });

  it("carries ?autorun=1 to a bank account only", async () => {
    serve([
      account({ kind: "bank", account_key: `bank:${BANK_ID}` }),
      account({
        kind: "skattekonto",
        account_key: "skattekonto",
        name: "Skattekonto",
        account_number: "1630",
        source: { type: "skatteverket_api", synced_at: null, stale: false },
      }),
    ]);
    renderWith(makeQueryClient(), true);

    expect(
      (await screen.findByText("Företagskonto"))
        .closest("a")
        ?.getAttribute("href"),
    ).toBe(`/reconciliation?account=bank%3A${BANK_ID}&autorun=1`);
    expect(
      screen.getByText("Skattekonto").closest("a")?.getAttribute("href"),
    ).toBe("/reconciliation?account=skattekonto");
    // No menu on the skattekonto: only a bank account is removed here.
    expect(
      screen.getAllByRole("button", { name: /Fler val för/ }),
    ).toHaveLength(1);
  });

  it("folds the balance accounts without a feed under their own group, and mutes a reconnect duplicate", async () => {
    serve([
      account({
        kind: "bank",
        account_key: `bank:${BANK_ID}`,
        superseded_by: "bank:1b4c5f1e-6d2a-4c8e-9f3b-1a2b3c4d5e6f",
      }),
      account({
        kind: "manual",
        account_key: "manual:2081",
        name: "Aktiekapital",
        account_number: "2081",
        source: { type: "manual", synced_at: null, stale: false },
        balance: null,
      }),
    ]);
    renderWith();

    const bank = await screen.findByText("Företagskonto");
    expect(bank.closest("tr")?.className).toContain("opacity-60");
    expect(screen.getByText(/ersatt/)).toBeTruthy();
    expect(screen.getByText("Övriga balanskonton")).toBeTruthy();
    expect(screen.queryByText("Aktiekapital")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Visa 1 konto" }));
    expect(screen.getByText("Aktiekapital")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Dölj" }));
    expect(screen.queryByText("Aktiekapital")).toBeNull();
  });
});
