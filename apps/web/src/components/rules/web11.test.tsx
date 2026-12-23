// @vitest-environment jsdom
import { TooltipProvider } from "@fortknox/ui/components/tooltip";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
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
import { StatementReconciliationPanel } from "@/components/bookkeeping/year-end/StatementReconciliationPanel";
import type { BookingReviewRule } from "@/lib/booking-review/match";
import type { StatementReconciliation } from "@/lib/reports/statement-reconciliation";
import sv from "@/messages/sv.json";
import { BookingBlockNotice } from "./BookingBlockNotice";
import BookingBlocks, { draftToBody } from "./BookingBlocks";

/** Fortknox-only cases: Accounted has no tests of these three components. */

type Call = { method: string; path: string; body: unknown };
type Reply = { status?: number; json: unknown };
const api = vi.hoisted(() => ({
  calls: [] as Call[],
  replies: {} as Record<string, Reply>,
}));
vi.mock("@/lib/extensions/api-fetch", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  apiFetch: async (
    path: string,
    init: { method?: string; body?: string } = {},
  ) => {
    const method = init.method ?? "GET";
    api.calls.push({
      method,
      path,
      body: init.body ? JSON.parse(init.body) : undefined,
    });
    const reply = api.replies[`${method} ${path}`];
    if (!reply) throw new Error(`no reply for ${method} ${path}`);
    return new Response(JSON.stringify(reply.json), {
      status: reply.status ?? 200,
    });
  },
}));

const show = (node: ReactNode) =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
        <TooltipProvider>{node}</TooltipProvider>
      </IntlProvider>
    </QueryClientProvider>,
  );

const block = (over: Partial<BookingReviewRule> = {}): BookingReviewRule => ({
  id: "v-1",
  rule_id: "r-1",
  version: 1,
  accounts: ["6250"],
  counterparty_key: "google cloud",
  counterparty_label: "Google Cloud",
  amount_from_sek: 5000,
  vat_treatment: "none",
  note: null,
  valid_from: "2026-10-29T00:00:00Z",
  created_by: "u-1",
  created_at: "2026-10-29T00:00:00Z",
  revoked_at: null,
  revoked_by: null,
  revoked_reason: null,
  ...over,
});
const answer = (rules: BookingReviewRule[], can_manage = true) => {
  api.replies["GET /rules/blocks"] = { json: { data: rules, can_manage } };
};
const writes = () => api.calls.filter((c) => c.method !== "GET");
const button = (name: string | RegExp) =>
  screen.getByRole<HTMLButtonElement>("button", { name });
const plain = (text: string | null | undefined) =>
  (text ?? "").replace(/\s+/g, " ");

beforeEach(() => {
  api.calls.length = 0;
  api.replies = {};
});
afterEach(cleanup);

describe("draftToBody", () => {
  const draft = {
    accounts: "",
    counterparty: "",
    amount: "",
    vat: "any" as const,
    note: "",
  };

  it("sends only what is set, each account once", () => {
    expect(
      draftToBody({
        accounts: "6250, 5410 6250",
        counterparty: " Google ",
        amount: "10 000,50",
        vat: "none",
        note: " fråga mig ",
      }),
    ).toEqual({
      ok: true,
      body: {
        accounts: ["6250", "5410"],
        counterparty: "Google",
        amount_from_sek: 10000.5,
        vat_treatment: "none",
        note: "fråga mig",
      },
    });
  });

  it("names what is wrong", () => {
    const error = (over: object) => draftToBody({ ...draft, ...over });
    expect(error({ accounts: "62" })).toEqual({
      ok: false,
      error: "error_accounts",
    });
    expect(error({ amount: "0" })).toEqual({
      ok: false,
      error: "error_amount",
    });
    expect(error({ note: "bara en not" })).toEqual({
      ok: false,
      error: "error_empty",
    });
  });
});

describe("BookingBlocks", () => {
  it("lists the active blocks in plain words and the archived behind the toggle", async () => {
    answer([
      block(),
      block({
        id: "v-2",
        rule_id: "r-2",
        accounts: ["5410"],
        counterparty_key: null,
        counterparty_label: null,
        amount_from_sek: null,
        vat_treatment: null,
        revoked_at: "2026-11-01T12:00:00Z",
        revoked_reason: "archived",
      }),
    ]);
    show(<BookingBlocks />);
    const cell = await screen.findByText(/Google Cloud/);
    expect(plain(cell.textContent)).toMatch(
      /^konto 6250 · Google Cloud · från 5 000 kr · /,
    );
    expect(screen.queryByText("konto 5410")).toBeNull();
    fireEvent.click(button("Visa arkiverade (1)"));
    expect(screen.getByText("konto 5410")).toBeTruthy();
    expect(screen.getByText(/^arkiverad /)).toBeTruthy();
  });

  it("offers a member who may not manage them no writes", async () => {
    answer([], false);
    show(<BookingBlocks />);
    expect(await screen.findByText("Inga spärrar.")).toBeTruthy();
    expect(
      screen.queryByRole("button", { name: "Lägg till spärr" }),
    ).toBeNull();
  });

  it("shows the load error with a retry", async () => {
    api.replies["GET /rules/blocks"] = { status: 500, json: {} };
    show(<BookingBlocks />);
    expect(await screen.findByText(sv.rules.blocks.load_failed)).toBeTruthy();
    answer([block()]);
    fireEvent.click(button(sv.common.retry));
    expect(await screen.findByText(/Google Cloud/)).toBeTruthy();
  });

  it("adds a block, shows a refusal in the form, and reads the list again", async () => {
    answer([]);
    show(<BookingBlocks />);
    fireEvent.click(
      await screen.findByRole("button", { name: "Lägg till spärr" }),
    );
    const dialog = within(screen.getByRole("dialog"));
    const save = () => dialog.getByRole("button", { name: "Lägg till" });
    fireEvent.click(save());
    expect(dialog.getByRole("alert").textContent).toBe(
      sv.rules.blocks.error_empty,
    );
    fireEvent.change(dialog.getByLabelText("Konton"), {
      target: { value: "6250" },
    });
    api.replies["POST /rules/blocks"] = {
      status: 409,
      json: {
        error: { code: "X", message: "Spärren finns redan.", message_en: "x" },
      },
    };
    fireEvent.click(save());
    await waitFor(() =>
      expect(dialog.getByRole("alert").textContent).toBe(
        "Spärren finns redan.",
      ),
    );
    api.replies["POST /rules/blocks"] = {
      status: 201,
      json: { data: block() },
    };
    answer([block()]);
    fireEvent.click(save());
    expect(await screen.findByText(/Google Cloud/)).toBeTruthy();
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(writes().at(-1)).toEqual({
      method: "POST",
      path: "/rules/blocks",
      body: { accounts: ["6250"] },
    });
  });

  it("archives a block by its rule id once confirmed", async () => {
    answer([block()]);
    api.replies["DELETE /rules/blocks/r-1"] = { json: { data: {} } };
    show(<BookingBlocks />);
    await screen.findByText(/Google Cloud/);
    fireEvent.keyDown(button(sv.rules.blocks.more), { key: "Enter" });
    fireEvent.click(await screen.findByRole("menuitem", { name: "Arkivera" }));
    expect(writes()).toEqual([]);
    answer([]);
    fireEvent.click(await screen.findByRole("button", { name: "Arkivera" }));
    expect(await screen.findByText(sv.rules.blocks.empty)).toBeTruthy();
    expect(writes()).toEqual([
      { method: "DELETE", path: "/rules/blocks/r-1", body: undefined },
    ]);
  });
});

describe("BookingBlockNotice", () => {
  const lines = [
    { account_number: "6250", debit_amount: 6000, credit_amount: 0 },
    { account_number: "2440", debit_amount: 0, credit_amount: 6000 },
  ];

  it("names the first block the registration meets and counts the others", async () => {
    answer([
      block(),
      block({
        id: "v-2",
        rule_id: "r-2",
        counterparty_key: null,
        counterparty_label: null,
      }),
      block({ id: "v-3", rule_id: "r-3", accounts: ["5410"] }),
    ]);
    show(
      <BookingBlockNotice
        lines={lines}
        counterparty="Google Cloud AB"
        amountSek={-6000}
      />,
    );
    const notice = await screen.findByText(/Fakturan träffar spärren/);
    expect(plain(notice.textContent)).toMatch(
      /spärren konto 6250 · Google Cloud · från 5 000 kr · .* och en spärr till, så/,
    );
  });

  it.each([
    ["the amount is below it", block(), 4999],
    ["the block is archived", block({ revoked_at: "2026-11-01" }), 6000],
  ])("says nothing when %s", async (_name, rule, amountSek) => {
    answer([rule]);
    const { container } = show(
      <BookingBlockNotice
        lines={lines}
        counterparty="Google Cloud AB"
        amountSek={amountSek}
      />,
    );
    await waitFor(() => expect(api.calls).toHaveLength(1));
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(container.textContent).toBe("");
  });
});

describe("StatementReconciliationPanel", () => {
  const GET = "GET /reports/statement-reconciliation?period_id=p1";
  const data = (disagreements: string[]): StatementReconciliation => ({
    fiscalYear: {
      id: "p1",
      name: "2026",
      start: "2026-01-01",
      end: "2026-12-31",
      isClosed: true,
    },
    figures: [
      {
        surface: "Bokfört resultat (konto 2099)",
        family: "ledger",
        aretsResultat: 1234,
      },
      {
        surface: "INK2R (3.26/3.27)",
        family: "statutory",
        aretsResultat: null,
        note: "Kunde inte beräknas.",
      },
    ],
    disagreements,
    isReconciled: disagreements.length === 0,
  });

  it("lays the figures side by side, a missing one as Saknas with its note", async () => {
    api.replies[GET] = { json: data([]) };
    show(<StatementReconciliationPanel periodId="p1" />);
    expect(await screen.findByText("Stämmer")).toBeTruthy();
    expect(screen.getByText(/^1\s234\skr$/)).toBeTruthy();
    expect(screen.getByText("Saknas")).toBeTruthy();
    expect(screen.getByText("Kunde inte beräknas.")).toBeTruthy();
  });

  it("flags a disagreement with its text", async () => {
    api.replies[GET] = { json: data(["INK2 visar 1 000 kr."]) };
    show(<StatementReconciliationPanel periodId="p1" />);
    expect(await screen.findByText("Avvikelser")).toBeTruthy();
    expect(screen.getByText("INK2 visar 1 000 kr.")).toBeTruthy();
  });

  it("fetches the same period again on Försök igen", async () => {
    show(<StatementReconciliationPanel periodId="p1" />);
    expect(
      await screen.findByText("Avstämningen kunde inte hämtas."),
    ).toBeTruthy();
    api.replies[GET] = { json: data([]) };
    fireEvent.click(button("Försök igen"));
    expect(await screen.findByText("Stämmer")).toBeTruthy();
    expect(api.calls).toHaveLength(2);
  });
});
