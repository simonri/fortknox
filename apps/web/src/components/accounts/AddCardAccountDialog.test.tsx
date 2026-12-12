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
import { afterEach, describe, expect, it, vi } from "vitest";
import sv from "@/messages/sv.json";
import AddCardAccountDialog from "./AddCardAccountDialog";

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
const router = vi.hoisted(() => ({ push: vi.fn() }));
vi.mock("@/lib/navigation/app-router", () => ({ useAppRouter: () => router }));
const cash = vi.hoisted(() => ({
  cashAccounts: [{ ledger_account: "1930", name: "Företagskonto" }],
}));
vi.mock("@/lib/reference-data/hooks", () => ({
  useCashAccounts: () => ({ ...cash, isLoading: false }),
}));
vi.mock("@/lib/reference-data/invalidate", () => ({
  invalidateReferenceData: vi.fn(async () => []),
}));
vi.mock("@/lib/bookkeeping/use-bas-reference", () => ({
  useBasReference: () => false,
}));

// Radix Select needs layout jsdom lacks: a native select carries the same value contract.
vi.mock("@fortknox/ui/components/select", async () => {
  const React = await import("react");
  const Ctx = React.createContext<{
    value: string;
    onValueChange: (v: string) => void;
    id?: string;
  }>({ value: "", onValueChange: () => {} });
  return {
    Select: ({
      value,
      onValueChange,
      children,
    }: {
      value: string;
      onValueChange: (v: string) => void;
      children: ReactNode;
    }) => (
      <Ctx.Provider value={{ value, onValueChange }}>{children}</Ctx.Provider>
    ),
    SelectTrigger: () => null,
    SelectValue: () => null,
    SelectContent: ({ children }: { children: ReactNode }) => {
      const ctx = React.useContext(Ctx);
      return (
        <select
          data-testid="select"
          value={ctx.value}
          onChange={(e) => ctx.onValueChange(e.target.value)}
        >
          <option value="" />
          {children}
        </select>
      );
    },
    SelectItem: ({
      value,
      disabled,
    }: {
      value: string;
      disabled?: boolean;
    }) => (
      <option value={value} disabled={disabled}>
        {value}
      </option>
    ),
  };
});

function renderDialog(
  props: Partial<Parameters<typeof AddCardAccountDialog>[0]> = {},
) {
  const onOpenChange = vi.fn();
  render(
    <IntlProvider locale="sv" messages={sv} onError={() => {}}>
      <AddCardAccountDialog open onOpenChange={onOpenChange} {...props} />
    </IntlProvider>,
  );
  return { onOpenChange };
}

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status });
}

afterEach(() => {
  cleanup();
  apiFetch.mockReset();
  router.push.mockReset();
});

describe("AddCardAccountDialog", () => {
  it("prefills the first unused ledger and says why 2890 was skipped", async () => {
    apiFetch.mockImplementation(async (path: string) => {
      if (path === "/bookkeeping/accounts/usage")
        return json({ data: [{ account_number: "2890", usage_count: 3 }] });
      expect(path).toMatch(
        /^\/bookkeeping\/account-balances\?accounts=2890&as_of=\d{4}-\d{2}-\d{2}$/,
      );
      return json({ data: [{ account_number: "2890", balance: -1250 }] });
    });
    renderDialog();
    const ledger = await waitFor(() => {
      const selects = screen.getAllByTestId("select") as HTMLSelectElement[];
      expect(selects).toHaveLength(3);
      return selects[2];
    });
    await waitFor(() => expect(ledger.value).toBe("2899"));
    const attention = screen.getByText(/har ett saldo på/);
    expect(attention.textContent).toMatch(
      /^2890 har ett saldo på 1\s250\skr .* kortet får 2899\./,
    );
    fireEvent.click(
      screen.getByRole("button", {
        name: sv.card_accounts.use_skipped.replace("{ledger}", "2890"),
      }),
    );
    expect(ledger.value).toBe("2890");
  });

  it("creates the card and goes on to the import with it preselected", async () => {
    apiFetch.mockImplementation(async () =>
      json({ data: { id: "card-1", name: "Amex företagskort" } }, 201),
    );
    renderDialog({ initialLedgerState: { taken: new Map(), usage: {} } });
    const [issuer] = screen.getAllByTestId("select") as HTMLSelectElement[];
    fireEvent.change(issuer, { target: { value: "amex" } });
    fireEvent.change(screen.getByLabelText(sv.card_accounts.last4_label), {
      target: { value: "1234, 5678" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: sv.card_accounts.submit }),
    );
    await waitFor(() =>
      expect(router.push).toHaveBeenCalledWith(
        "/import?mode=bank&account=card-1",
      ),
    );
    const [path, init] = apiFetch.mock.calls[0];
    expect(path).toBe("/cash-accounts");
    expect(JSON.parse(init.body)).toEqual({
      kind: "card",
      name: `Amex ${sv.card_accounts.name_suffix}`,
      currency: "SEK",
      card_issuer: "amex",
      ledger_account: "2890",
      card_last4: ["1234", "5678"],
    });
  });

  it("refuses a last-four entry that is not groups of four digits", () => {
    renderDialog({ initialLedgerState: { taken: new Map(), usage: {} } });
    const [issuer] = screen.getAllByTestId("select") as HTMLSelectElement[];
    fireEvent.change(issuer, { target: { value: "pleo" } });
    fireEvent.change(screen.getByLabelText(sv.card_accounts.last4_label), {
      target: { value: "123" },
    });
    expect(screen.getByText(sv.card_accounts.last4_invalid)).toBeTruthy();
    expect(
      (
        screen.getByRole("button", {
          name: sv.card_accounts.submit,
        }) as HTMLButtonElement
      ).disabled,
    ).toBe(true);
  });
});
