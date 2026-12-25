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
import type { ComponentProps } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { SkattekontoLinkProposalsDialog } from "@/components/skattekonto/SkattekontoLinkProposalsDialog";
import { useSkattekontoLedgerProposalCount } from "@/components/skattekonto/use-ledger-proposal-count";
import { useSkattekontoAccount } from "@/components/skattekonto/use-skattekonto-account";
import { Toaster } from "@/components/ui/toaster";
import sv from "@/messages/sv.json";

/** tax.web.03 (no Accounted test of these files): the set the bulk link previews and sends, its undo, and the two reads. */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
const push = vi.hoisted(() => vi.fn());
vi.mock("@/lib/navigation/app-router", () => ({
  useAppRouter: () => ({ push }),
}));
const active = vi.hoisted(() => ({ company: null as { id: string } | null }));
vi.mock("@/contexts/CompanyContext", () => ({
  useCompanyOptional: () => active,
}));

const BASE = "/reconciliation/accounts/skattekonto";
const items = (offset: number) =>
  `GET ${BASE}/items?bucket=proposed&limit=200&offset=${offset}`;
const COUNT = `GET ${BASE}/items?bucket=proposed&limit=1`;
const LINKS = `POST ${BASE}/links`;
const unlink = (id: string) => `DELETE ${BASE}/links/${id}`;
const ACCOUNT = "GET /settings/skattekonto-account?view=account";

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });
let answers: Record<string, (body: unknown) => Response>;
const sent = (key: string) =>
  apiFetch.mock.calls
    .filter(([path, init]) => `${init?.method ?? "GET"} ${path}` === key)
    .map(([, init]) => (init?.body ? JSON.parse(init.body) : undefined));

const item = (n: number, proposal: object = {}) => ({
  item_id: `row-${n}`,
  item_type: "skattekonto_transaction",
  bucket: "proposed",
  amount: -100,
  proposal: {
    journal_entry_id: `je-${n}`,
    voucher_series: "A",
    voucher_number: n,
    entry_date: "2026-11-12",
    description: `Skatt ${n}`,
    ...proposal,
  },
});
const page =
  (rows: unknown[], has_more = false) =>
  () =>
    json({ data: { items: rows, has_more } });
type Pair = { external_ids: string[]; journal_entry_ids: string[] };
const linkEvery = (body: unknown) =>
  json({
    data: {
      applied: (body as { pairs: Pair[] }).pairs.flatMap((p) =>
        p.external_ids.map((external_id) => ({
          external_id,
          journal_entry_id: p.journal_entry_ids[0],
        })),
      ),
      skipped: [],
    },
  });

beforeEach(() => {
  answers = {};
  apiFetch.mockImplementation(
    async (path: string, init?: { method?: string; body?: string }) => {
      const key = `${init?.method ?? "GET"} ${path}`;
      const answer = answers[key];
      if (!answer) throw new Error(`unanswered: ${key}`);
      return answer(init?.body ? JSON.parse(init.body) : undefined);
    },
  );
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  active.company = null;
});

describe("SkattekontoLinkProposalsDialog", () => {
  const calls = { onOpenChange: vi.fn(), onLinked: vi.fn() };
  const show = (
    extra: Partial<ComponentProps<typeof SkattekontoLinkProposalsDialog>> = {},
  ) =>
    act(async () => {
      render(
        <IntlProvider locale="sv" messages={sv}>
          <SkattekontoLinkProposalsDialog
            open
            skattekontoAccount="1630"
            {...calls}
            {...extra}
          />
          <Toaster />
        </IntlProvider>,
      );
    });
  const press = (name: string) =>
    act(async () => {
      fireEvent.click(screen.getByRole("button", { name }));
    });
  const dialogText = () =>
    screen.getByRole("dialog").textContent?.replace(/\s/g, " ");

  it("previews every page's pairs, a combined proposal as one", async () => {
    const pair = {
      journal_entry_id: "je-1",
      voucher_number: 1,
      external_ids: ["row-1", "row-2"],
    };
    answers[items(0)] = page([item(1, pair), item(2, pair)], true);
    answers[items(200)] = page([item(3, { voucher_number: null })]);
    await show({ skattekontoAccount: "2012" });
    expect(
      screen.getByText("Koppla 3 händelser som redan finns i bokföringen"),
    ).toBeTruthy();
    expect(dialogText()).toMatch(
      /3 skattekontohändelser på totalt .300 kr finns redan i 2 verifikat på konto 2012/,
    );
    expect(
      screen
        .getAllByRole("listitem")
        .map((li) => li.textContent?.replace(/\s/g, " ")),
    ).toEqual([
      expect.stringMatching(/^A1Skatt 12 händelser.200 kr$/),
      expect.stringMatching(/^2026-11-12Skatt 31 händelse.100 kr$/),
    ]);
  });

  it("links the whole set 25 pairs at a time, and undoes exactly what it linked", async () => {
    const rows = Array.from({ length: 26 }, (_, i) => item(i + 1));
    answers[items(0)] = page(rows);
    answers[LINKS] = linkEvery;
    for (const r of rows)
      answers[unlink(r.item_id)] = () =>
        json({}, r.item_id === "row-26" ? 409 : 200);
    await show();
    expect(screen.getAllByRole("listitem")).toHaveLength(6);
    expect(screen.getByText("och 20 verifikat till")).toBeTruthy();

    await press("Koppla 26 händelser");
    const bodies = sent(LINKS) as { pairs: Pair[] }[];
    expect(bodies.map((b) => b.pairs.length)).toEqual([25, 1]);
    expect(bodies[1]).toEqual({
      pairs: [{ external_ids: ["row-26"], journal_entry_ids: ["je-26"] }],
    });
    expect(await screen.findByText("26 händelser kopplade")).toBeTruthy();
    expect(screen.getByText(/^Till 26 verifikat som redan finns/)).toBeTruthy();
    expect(calls.onOpenChange).toHaveBeenCalledWith(false);
    expect(calls.onLinked).toHaveBeenCalledOnce();

    fireEvent.click(screen.getByText("Ångra"));
    await waitFor(() => expect(calls.onLinked).toHaveBeenCalledTimes(2));
    expect(rows.every((r) => sent(unlink(r.item_id)).length === 1)).toBe(true);
    expect(
      await screen.findByText(/^1 koppling kunde inte tas bort/),
    ).toBeTruthy();
  });

  it("says why a pair was left out", async () => {
    answers[items(0)] = page([item(1), item(2)]);
    answers[LINKS] = () =>
      json({
        data: {
          applied: [{ external_id: "row-1", journal_entry_id: "je-1" }],
          skipped: [{ message: "Redan bokförd" }],
        },
      });
    await show();
    await press("Koppla 2 händelser");
    expect(await screen.findByText("1 händelse kopplad")).toBeTruthy();
    expect(
      screen.getByText("1 händelse kunde inte kopplas: Redan bokförd"),
    ).toBeTruthy();
    expect(calls.onLinked).toHaveBeenCalledOnce();
  });

  it("stops at a refused request and reloads nothing when none linked", async () => {
    answers[items(0)] = page(Array.from({ length: 26 }, (_, i) => item(i + 1)));
    answers[LINKS] = () =>
      json({ error: { code: "X", message: "Ingen behörighet" } }, 403);
    await show();
    await press("Koppla 26 händelser");
    expect(
      await screen.findByText("Kunde inte koppla händelserna"),
    ).toBeTruthy();
    expect(
      screen.getByText("26 händelser kunde inte kopplas: Ingen behörighet"),
    ).toBeTruthy();
    expect(sent(LINKS)).toHaveLength(1);
    expect(screen.queryByText("Ångra")).toBeNull();
    expect(calls.onLinked).not.toHaveBeenCalled();
  });

  it("points at Matcha manuellt when nothing is proposed", async () => {
    answers[items(0)] = page([]);
    await show({ skattekontoAccount: "2012" });
    expect(screen.getByText("Inga exakta förslag att koppla")).toBeTruthy();
    expect(dialogText()).toContain("Inget verifikat på konto 2012 motsvarar");
    await press("Öppna Matcha manuellt");
    expect(calls.onOpenChange).toHaveBeenCalledWith(false);
    expect(push).toHaveBeenCalledWith(
      "/reconciliation?account=skattekonto&mode=match",
    );
  });

  it("says when the row the person came from is not in the set", async () => {
    answers[items(0)] = page([item(1)]);
    const onManual = vi.fn();
    await show({ focusRowId: "row-1", onManual });
    expect(screen.queryByText(/Händelsen du öppnade ingår inte/)).toBeNull();
    cleanup();
    await show({ focusRowId: "row-9", onManual });
    expect(screen.getByText(/Händelsen du öppnade ingår inte/)).toBeTruthy();
    await press("Öppna Matcha manuellt");
    expect(onManual).toHaveBeenCalledOnce();
    expect(push).not.toHaveBeenCalled();
  });

  it("says a failed read and reads again", async () => {
    answers[items(0)] = () => json({}, 500);
    await show();
    expect(
      screen.getByText("Kunde inte hämta förslagen. Försök igen."),
    ).toBeTruthy();
    answers[items(0)] = page([item(1)]);
    await press("Försök igen");
    expect(
      screen.getByRole("button", { name: "Koppla 1 händelse" }),
    ).toBeTruthy();
  });
});

describe("useSkattekontoLedgerProposalCount", () => {
  it("reads the total when enabled, again on refresh, and is null after a failed read", async () => {
    answers[COUNT] = () => json({ data: { total_count: 7 } });
    const { result, rerender } = renderHook(
      ({ on }) => useSkattekontoLedgerProposalCount(on),
      {
        initialProps: { on: false },
      },
    );
    expect(result.current.count).toBeNull();
    expect(apiFetch).not.toHaveBeenCalled();
    rerender({ on: true });
    await waitFor(() => expect(result.current.count).toBe(7));
    answers[COUNT] = () => json({ data: {} });
    act(() => result.current.refresh());
    await waitFor(() => expect(result.current.count).toBe(0));
    answers[COUNT] = () => json({}, 404);
    act(() => result.current.refresh());
    await waitFor(() => expect(result.current.count).toBeNull());
  });
});

describe("useSkattekontoAccount", () => {
  // The reads are cached per company for the page's life, so each case has its own company.
  it("reads the company's account once, 1630 until it lands", async () => {
    active.company = { id: "ef" };
    answers[ACCOUNT] = () => json({ data: { account: "2012" } });
    const first = renderHook(() => useSkattekontoAccount());
    expect(first.result.current).toBe("1630");
    await waitFor(() => expect(first.result.current).toBe("2012"));
    const second = renderHook(() => useSkattekontoAccount());
    await waitFor(() => expect(second.result.current).toBe("2012"));
    expect(sent(ACCOUNT)).toHaveLength(1);
  });

  it("keeps 1630 without a company and for an account it does not know", async () => {
    const none = renderHook(() => useSkattekontoAccount());
    expect(none.result.current).toBe("1630");
    expect(apiFetch).not.toHaveBeenCalled();
    active.company = { id: "odd" };
    answers[ACCOUNT] = () => json({ data: { account: "1930" } });
    const odd = renderHook(() => useSkattekontoAccount());
    await act(async () => {});
    expect(sent(ACCOUNT)).toHaveLength(1);
    expect(odd.result.current).toBe("1630");
  });

  it("retries a failed read on the next mount", async () => {
    active.company = { id: "offline" };
    const failed = renderHook(() => useSkattekontoAccount());
    await act(async () => {});
    expect(failed.result.current).toBe("1630");
    answers[ACCOUNT] = () => json({ data: { account: "2012" } });
    const next = renderHook(() => useSkattekontoAccount());
    await waitFor(() => expect(next.result.current).toBe("2012"));
  });
});
