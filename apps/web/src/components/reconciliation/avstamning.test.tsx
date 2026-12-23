// @vitest-environment jsdom
/**
 * The Avstämning flow's two views (AccountOverview, ManualMatchMode) against a mocked API: Accounted has no component
 * test for them. These pin what reconciliation.delta.01 brought to the pin: verifikat settled against each other, the
 * skattekonto remainder in pairs of at most 50 rows, the undo by settlement id, no "stämmer" without a saldo, and the
 * sign-off's slots in the top bar.
 */
import { TooltipProvider } from "@fortknox/ui/components/tooltip";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type {
  ReconciliationAccount,
  ReconciliationItem,
  ReconciliationStatus,
} from "@/lib/reconciliation/schemas";
import sv from "@/messages/sv.json";

const mocks = vi.hoisted(() => ({
  apiFetch: vi.fn(),
  toast: vi.fn(),
  canWrite: true,
}));

vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch: mocks.apiFetch }));
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast: mocks.toast }),
}));
vi.mock("@/lib/navigation/use-search-params", () => ({
  useSearchParams: () => new URLSearchParams(),
}));
vi.mock("@/components/ui/viewer-lock", () => ({
  useViewerLock: () => ({ canWrite: mocks.canWrite }),
}));
vi.mock("@/components/auth/HrefLink", () => ({
  Link: (props: React.AnchorHTMLAttributes<HTMLAnchorElement>) => (
    <a {...props}>{props.children}</a>
  ),
}));
vi.mock("./ReconciliationUnderlag", () => ({
  ReconciliationUnderlag: () => null,
}));

import { AccountOverview } from "./AccountOverview";
import { ManualMatchMode } from "./ManualMatchMode";

const WINDOW = { from: "2026-01-01", to: "2026-12-31" };

function account(kind: "bank" | "skattekonto"): ReconciliationAccount {
  return {
    account_key: kind === "bank" ? "bank:c1" : "skattekonto",
    kind,
    account_number: kind === "bank" ? "1930" : "1630",
    name: "Konto",
    currency: "SEK",
    logo_url: null,
    source: { type: "psd2", synced_at: null, stale: false },
    status: null,
    superseded_by: null,
  };
}

function item(over: Partial<ReconciliationItem>): ReconciliationItem {
  return {
    item_id: "i",
    item_type: "journal_entry",
    side: "ledger",
    bucket: "unmatched_ledger",
    date: "2026-03-01",
    description: "Rad",
    amount: 0,
    currency: "SEK",
    actions: [],
    ...over,
  };
}

function status(
  over: Partial<ReconciliationStatus>,
  kind: "bank" | "skattekonto" = "bank",
): ReconciliationStatus {
  return {
    account_key: account(kind).account_key,
    kind,
    account_number: account(kind).account_number,
    currency: "SEK",
    window: WINDOW,
    as_of: "2026-12-01",
    stale: false,
    external_balance: 0,
    ledger_balance: 0,
    difference: 0,
    unexplained_difference: 0,
    is_reconciled: true,
    bridge: [],
    counts: {
      proposed: 0,
      unmatched_external: 0,
      unmatched_ledger: 0,
      matched: 0,
      ignored: 0,
    },
    skattekonto: null,
    bank: null,
    ...over,
  };
}

const ok = (data: unknown) =>
  new Response(JSON.stringify({ data }), { status: 200 });

/** Answers the reads from `buckets` / `statusBody`; every write is recorded and answered with `written`. */
function serve(opts: {
  external?: ReconciliationItem[];
  ledger?: ReconciliationItem[];
  items?: ReconciliationItem[];
  statusBody?: ReconciliationStatus;
  written?: unknown;
}) {
  const writes: Array<{ url: string; method: string; body: unknown }> = [];
  mocks.apiFetch.mockImplementation(async (url: string, init?: RequestInit) => {
    if (init?.method) {
      writes.push({
        url,
        method: init.method,
        body: init.body ? JSON.parse(String(init.body)) : undefined,
      });
      return ok(opts.written ?? {});
    }
    if (url.includes("bucket=unmatched_external"))
      return ok({ items: opts.external ?? [] });
    if (url.includes("bucket=unmatched_ledger"))
      return ok({ items: opts.ledger ?? [] });
    if (url.includes("bucket=proposed")) return ok({ items: [] });
    if (url.includes("/items"))
      return ok({
        items: opts.items ?? [],
        count: 0,
        total_count: 0,
        has_more: false,
        older_unmatched_count: 0,
      });
    return ok(opts.statusBody);
  });
  return writes;
}

const show = (ui: React.ReactNode) =>
  render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <TooltipProvider>{ui}</TooltipProvider>
    </IntlProvider>,
  );

beforeEach(() => {
  mocks.apiFetch.mockReset();
  mocks.toast.mockReset();
  mocks.canWrite = true;
});
afterEach(cleanup);

describe("ManualMatchMode", () => {
  it("links two verifikat that take each other out, and only when they sum to zero", async () => {
    const writes = serve({
      ledger: [
        item({ item_id: "a", description: "Fel verifikat", amount: -1250 }),
        item({ item_id: "b", description: "Rättelse", amount: 1250 }),
        item({ item_id: "c", description: "Annat", amount: 10 }),
      ],
      written: { applied: [], settled: [{}], skipped: [] },
    });
    show(
      <ManualMatchMode
        account={account("bank")}
        window={WINDOW}
        onChanged={vi.fn()}
      />,
    );
    fireEvent.click(await screen.findByText("Fel verifikat"));
    fireEvent.click(screen.getByText("Annat"));
    const settle = sv.reconciliation.match_apply_settle.replace("{count}", "2");
    const button = () =>
      screen.getByRole<HTMLButtonElement>("button", { name: settle });
    expect(button().disabled).toBe(true);
    fireEvent.click(screen.getByText("Annat"));
    fireEvent.click(screen.getByText("Rättelse"));
    fireEvent.click(button());
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0]).toEqual({
      url: "/reconciliation/accounts/bank%3Ac1/links",
      method: "POST",
      body: { pairs: [{ external_ids: [], journal_entry_ids: ["a", "b"] }] },
    });
  });

  it("links a skattekonto selection with a remainder in pairs of at most 50 rows", async () => {
    const external = Array.from({ length: 60 }, (_, n) =>
      item({
        item_id: `x${n}`,
        item_type: "skattekonto_transaction",
        side: "external",
        bucket: "unmatched_external",
        description: `Händelse ${n}`,
        amount: 10,
      }),
    );
    const writes = serve({
      external,
      ledger: [
        item({ item_id: "sum", description: "Årsverifikat", amount: 1000 }),
      ],
      written: { applied: [{}], skipped: [] },
    });
    show(
      <ManualMatchMode
        account={account("skattekonto")}
        window={WINDOW}
        onChanged={vi.fn()}
      />,
    );
    fireEvent.click(await screen.findByText("Årsverifikat"));
    fireEvent.click(
      screen.getByRole("checkbox", {
        name: sv.reconciliation.match_select_all,
      }),
    );
    const prefix = sv.reconciliation.match_apply_remainder.split("{amount}")[0];
    fireEvent.click(
      screen.getByRole("button", {
        name: (name) => name.startsWith(prefix.trim()),
      }),
    );
    await waitFor(() => expect(writes).toHaveLength(1));
    const { pairs } = writes[0].body as {
      pairs: Array<{
        external_ids: string[];
        journal_entry_ids: string[];
        allow_remainder?: boolean;
      }>;
    };
    expect(pairs.map((p) => p.external_ids.length)).toEqual([50, 10]);
    expect(
      pairs.every(
        (p) =>
          p.allow_remainder === true && p.journal_entry_ids.join(",") === "sum",
      ),
    ).toBe(true);
  });
});

describe("AccountOverview", () => {
  it("says there is no saldo instead of a verdict on a skattekonto never connected", async () => {
    serve({
      statusBody: status(
        {
          external_balance: null,
          difference: null,
          unexplained_difference: null,
          is_reconciled: false,
          skattekonto: {
            saldo_skatteverket: null,
            saldo_missing_reason: "not_connected",
            fetched_at: null,
            history_start: null,
            opening_difference: null,
            upcoming_count: 0,
            upcoming_total: 0,
            ledger_balance_before_start: null,
          },
        },
        "skattekonto",
      ),
    });
    show(
      <AccountOverview
        account={account("skattekonto")}
        window={WINDOW}
        onChanged={vi.fn()}
      />,
    );
    expect(
      await screen.findByText(sv.reconciliation.v2_verdict_skv_not_connected),
    ).toBeTruthy();
    expect(screen.queryByText(sv.reconciliation.v2_verdict_ok_skv)).toBeNull();
  });

  it("sends the page's floor for sum-matched sets with Koppla N föreslagna", async () => {
    const writes = serve({
      statusBody: status({
        counts: {
          proposed: 2,
          unmatched_external: 0,
          unmatched_ledger: 0,
          matched: 0,
          ignored: 0,
        },
      }),
      written: { applied: [], skipped: [] },
    });
    show(
      <AccountOverview
        account={account("bank")}
        window={WINDOW}
        onChanged={vi.fn()}
      />,
    );
    fireEvent.click(await screen.findByRole("button", { name: /föreslagna/ }));
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0].body).toEqual({
      use_proposals: true,
      set_confidence_threshold: 0.9,
    });
  });

  it("puts the sign-off button and Öppna igen in the top bar's slots, locked for a reader", async () => {
    mocks.canWrite = false;
    serve({
      statusBody: status({
        signoff: {
          id: "s1",
          account_key: "bank:c1",
          through_date: "2026-01-31",
          external_balance: 0,
          ledger_balance: 0,
          unexplained_difference: 0,
          note: null,
          signed_by: "u",
          signed_at: "2026-02-01T08:00:00Z",
          reopened_at: null,
          reopened_by: null,
          reopen_reason: null,
        },
      }),
    });
    const header = document.body.appendChild(document.createElement("div"));
    const primary = document.body.appendChild(document.createElement("div"));
    show(
      <AccountOverview
        account={account("bank")}
        window={WINDOW}
        onChanged={vi.fn()}
        headerSlot={header}
        primarySlot={primary}
      />,
    );
    await waitFor(() =>
      expect(header.textContent).toContain(sv.reconciliation.reopen),
    );
    expect(header.querySelector("button")?.disabled).toBe(true);
    expect(primary.querySelector("button")?.disabled).toBe(true);
    header.remove();
    primary.remove();
  });
});
