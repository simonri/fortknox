// @vitest-environment jsdom
import { createRouter } from "@tanstack/react-router";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import type { AnchorHTMLAttributes, ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Toaster } from "@/components/ui/toaster";
import sv from "@/messages/sv.json";
import { Route } from "@/routes/_app/skattekonto";
import { routeTree } from "@/routeTree.gen";
import type { StoredSkattekontoTransaction } from "@/types/skatteverket";

/**
 * tax.web.01 (no Accounted test renders the page): Skattekontot against the API: the connection states, the saldo and
 * its next charge, the shortfall less what the bank already pays, the bands, and each change's request and the sentence
 * that answers it. The dialogs have their own files; here they are the handles the page gives them.
 */

const EXT = "/extensions/ext/skatteverket";
const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
const access = vi.hoisted(() => ({ canWrite: true, capability: true }));
const COMPANY = vi.hoisted(() => ({ company: { id: "c1" }, role: "owner" }));
vi.mock("@/contexts/CompanyContext", () => ({
  useCompany: () => COMPANY,
  useCapability: () => access.capability,
}));
vi.mock("@/lib/hooks/use-can-write", () => ({
  useCanWrite: () => ({ canWrite: access.canWrite }),
}));
vi.mock("@tanstack/react-router", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@tanstack/react-router")>()),
  Link: ({ to, children }: { to: string; children: ReactNode }) => (
    <a href={to}>{children}</a>
  ),
}));
vi.mock("@/components/auth/HrefLink", () => ({
  Link: (props: AnchorHTMLAttributes<HTMLAnchorElement>) => <a {...props} />,
}));
vi.mock("@/components/dashboard/StartCard", () => ({
  StartCard: ({ title }: { title: string }) => <div>{title}</div>,
}));
vi.mock("@/components/skattekonto/SkattekontoBookDialog", () => ({
  default: ({
    row,
    onBooked,
    onMatch,
  }: {
    row: StoredSkattekontoTransaction;
    onBooked: (id: string, result: object) => void;
    onMatch: () => void;
  }) => (
    <div data-testid="book">
      {row.id}
      <button
        type="button"
        onClick={() =>
          onBooked(row.id, {
            journal_entry_id: "je9",
            voucher_series: "A",
            voucher_number: 12,
          })
        }
      >
        bokfört
      </button>
      <button type="button" onClick={onMatch}>
        till match
      </button>
    </div>
  ),
}));
vi.mock("@/components/skattekonto/SkattekontoMatchDialog", () => ({
  SkattekontoMatchDialog: ({
    row,
    rows,
    open,
    skattekontoAccount,
  }: {
    row: StoredSkattekontoTransaction | null;
    rows?: StoredSkattekontoTransaction[] | null;
    open: boolean;
    skattekontoAccount: string;
  }) =>
    open ? (
      <div data-testid="match">
        {(rows ?? [row]).map((r) => r?.id).join(",")} {skattekontoAccount}
      </div>
    ) : null,
}));
vi.mock("@/components/skattekonto/SkattekontoLinkProposalsDialog", () => ({
  SkattekontoLinkProposalsDialog: () => <div data-testid="link-all" />,
}));
vi.mock("@/components/payments/PaySkattekontoViaBankDialog", () => ({
  default: () => <div data-testid="bank-payment" />,
}));

const row = (id: string, values: object = {}) => ({
  id,
  transaktionsdatum: "2026-11-12",
  forfallodatum: null,
  ranteberakningsdatum: null,
  transaktionstext: `Händelse ${id}`,
  belopp_skatteverket: -100,
  status: "booked",
  journal_entry_id: null,
  is_ignored: false,
  match_suggestion: null,
  ...values,
});
const UPCOMING = { status: "upcoming", forfallodatum: "2099-01-12" };
const SALDO = {
  informationstext: ["Driftstopp på lördag."],
  saldoSkatteverket: 1000,
  saldoKronofogden: 0,
  rantaSkatteverket: 0,
  rantaKronofogden: 0,
  ocrNummer: "1655446688087",
};

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });

type Tx = Record<"booked" | "overdue" | "upcoming" | "ignored", object[]> & {
  ignored_count: number;
  skattekonto_account?: string;
  opening_balance_date?: string | null;
};
let tx: Tx;
let answers: Record<string, () => Response | Promise<Response>>;
const SALDO_READ = `GET ${EXT}/skattekonto/saldo`;
const SYNC = `POST ${EXT}/skattekonto/sync`;
const ignorePath = (id: string) =>
  `${EXT}/skattekonto/transaktioner/${id}/ignore`;

beforeEach(() => {
  access.canWrite = true;
  access.capability = true;
  window.history.replaceState(null, "", "/skattekonto");
  tx = { booked: [], overdue: [], upcoming: [], ignored: [], ignored_count: 0 };
  answers = {
    [`GET ${EXT}/status`]: () => json({ connected: true }),
    [SALDO_READ]: () =>
      json({
        data: SALDO,
        fetchedAt: "2026-11-12T05:00:00Z",
        lastSyncedAt: null,
      }),
    [`GET ${EXT}/skattekonto/transaktioner?include_ignored=1`]: () =>
      json({ data: tx }),
    "GET /skattekonto/payment-orders": () => json({ data: [] }),
    "GET /payments/availability": () => json({ data: { available: false } }),
    "GET /reconciliation/accounts/skattekonto/items?bucket=proposed&limit=1":
      () => json({ data: { total_count: 0 } }),
  };
  apiFetch.mockReset();
  apiFetch.mockImplementation(
    async (path: string, init?: { method?: string }) => {
      const answer = answers[`${init?.method ?? "GET"} ${path}`];
      if (!answer) throw new Error(`unexpected ${path}`);
      return answer();
    },
  );
});
afterEach(() => {
  // The toast store outlives a render: dismiss what a case left behind.
  for (const close of document.querySelectorAll<HTMLElement>("[toast-close]"))
    fireEvent.click(close);
  cleanup();
});

async function show() {
  const Page = Route.options.component as React.ComponentType & {
    preload?: () => Promise<unknown>;
  };
  await Page.preload?.();
  await act(async () => {
    render(
      <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
        <Page />
        <Toaster />
      </IntlProvider>,
    );
  });
}

const sent = (method: string, path: string) =>
  apiFetch.mock.calls
    .filter(([p, init]) => p === path && (init?.method ?? "GET") === method)
    .map(([, init]) => (init?.body ? JSON.parse(init.body) : undefined));
const click = async (name: string | RegExp) =>
  act(async () => {
    fireEvent.click(screen.getByRole("button", { name }));
  });
const inRow = (text: string) =>
  within(screen.getByText(text).closest("tr") as HTMLElement);
const clickIn = async (text: string, name: string) =>
  act(async () => {
    fireEvent.click(inRow(text).getByRole("button", { name }));
  });
const pageText = () =>
  (document.body.textContent ?? "").replace(/[\s\u00a0]+/g, " ");

describe("/skattekonto", () => {
  it("is a route with the list silhouette while it loads", () => {
    expect(
      createRouter({ routeTree }).routesByPath["/skattekonto"],
    ).toBeTruthy();
    const Pending = Route.options.pendingComponent as React.ComponentType;
    expect(
      render(
        <IntlProvider locale="sv" messages={sv}>
          <Pending />
        </IntlProvider>,
      ).container.querySelector('[aria-busy="true"]'),
    ).toBeTruthy();
  });

  describe("the connection", () => {
    it("offers to connect when there is neither a connection nor a row", async () => {
      answers[SALDO_READ] = () => json({ code: "NOT_CONNECTED" }, 401);
      await show();
      expect(screen.getByText(sv.start_cards.skattekonto_title)).toBeTruthy();
      expect(screen.queryByRole("table")).toBeNull();
    });

    it("keeps the imported rows without a connection, and no saldo", async () => {
      answers[SALDO_READ] = () => json({ code: "NOT_CONNECTED" }, 401);
      tx.booked = [row("a")];
      await show();
      expect(screen.getByText("Händelse a")).toBeTruthy();
      expect(
        screen.getByText(sv.skattekonto.imported_not_connected_attn),
      ).toBeTruthy();
      expect(screen.queryByText("Saldo hos Skatteverket")).toBeNull();
    });

    it("says a failed read failed and reads again on demand", async () => {
      const ok = answers[SALDO_READ];
      answers[SALDO_READ] = () => json({}, 500);
      await show();
      expect(screen.getByText("Kunde inte hämta skattekontot")).toBeTruthy();
      answers[SALDO_READ] = ok;
      await click("Försök igen");
      expect(screen.getByText("Saldo hos Skatteverket")).toBeTruthy();
    });

    it("swaps the sync for Anslut igen on a dead session, the saldo still shown", async () => {
      answers[`GET ${EXT}/status`] = () =>
        json({ connected: true, needsReconsent: true });
      await show();
      expect(
        screen.getByRole("link", { name: "Anslut igen" }).getAttribute("href"),
      ).toBe("/settings/skatteverket");
      expect(screen.queryByText("Synkronisera nu")).toBeNull();
      expect(screen.getByText("Saldo hos Skatteverket")).toBeTruthy();
    });

    it("syncs, says what came and reads the page again", async () => {
      answers[SYNC] = () => json({ data: { booked: 3, upcoming: 1 } });
      await show();
      await click("Synkronisera nu");
      expect(screen.getByText("3 bokförda, 1 kommande")).toBeTruthy();
      expect(sent("GET", `${EXT}/skattekonto/saldo`)).toHaveLength(2);
    });

    it("reads a sync's 401 by its code: an expired session reconnects, no connection connects", async () => {
      answers[SYNC] = () => json({ code: "SESSION_EXPIRED" }, 401);
      await show();
      await click("Synkronisera nu");
      expect(screen.getByRole("link", { name: "Anslut igen" })).toBeTruthy();
      expect(screen.getByText("Synk misslyckades")).toBeTruthy();
      cleanup();
      answers[SYNC] = () => json({ code: "NOT_CONNECTED" }, 401);
      await show();
      await click("Synkronisera nu");
      expect(screen.getByText(sv.start_cards.skattekonto_title)).toBeTruthy();
    });

    it("reads again when the person comes back to the tab with a dead connection only", async () => {
      await show();
      const back = () =>
        act(async () => {
          document.dispatchEvent(new Event("visibilitychange"));
        });
      await back();
      expect(sent("GET", `${EXT}/skattekonto/saldo`)).toHaveLength(1);
      cleanup();
      answers[`GET ${EXT}/status`] = () =>
        json({ connected: true, needsReconsent: true });
      await show();
      await back();
      await back();
      expect(sent("GET", `${EXT}/skattekonto/saldo`)).toHaveLength(3);
    });
  });

  describe("the next charge", () => {
    beforeEach(() => {
      tx.upcoming = [
        row("u1", { ...UPCOMING, belopp_skatteverket: -1500.1 }),
        row("u2", { ...UPCOMING, belopp_skatteverket: -500 }),
        row("u3", { ...UPCOMING, forfallodatum: "2099-02-12" }),
      ];
    });

    it("sums the earliest due date, an ignored charge included, and says what is missing", async () => {
      tx.ignored = [
        row("i1", {
          ...UPCOMING,
          belopp_skatteverket: -200,
          is_ignored: true,
        }),
        row("i2", { is_ignored: true }),
      ];
      tx.ignored_count = 2;
      await show();
      expect(pageText()).toContain("3 händelser");
      expect(pageText()).toMatch(/Saldot saknar 1 200,10 kr/);
    });

    it("counts the bank payments already on their way", async () => {
      const order = { executed_at: null, signing: null };
      answers["GET /skattekonto/payment-orders"] = () =>
        json({
          data: [
            { ...order, amount: 600.1, status: "approved" },
            {
              amount: 300,
              status: "executed",
              executed_at: "2026-11-12T04:00:00Z",
              signing: null,
            },
          ],
        });
      await show();
      expect(pageText()).toMatch(/Saldot saknar 400 kr/);
      cleanup();
      answers["GET /skattekonto/payment-orders"] = () =>
        json({ data: [{ ...order, amount: 1000.1, status: "accepted" }] });
      await show();
      expect(pageText()).not.toContain("Saldot saknar");
    });

    it("counts nothing when the payments cannot be read", async () => {
      answers["GET /skattekonto/payment-orders"] = () => json({}, 500);
      await show();
      expect(pageText()).toMatch(/Saldot saknar 1 000,10 kr/);
    });

    it("shows the details to pay by hand, and the bank where it is switched on", async () => {
      await show();
      await click("Visa betalningsuppgifter");
      const dialog = screen.getByRole("dialog");
      expect(dialog.textContent).toContain("5050-1055");
      expect(dialog.textContent).toContain("1655446688087");
      expect(within(dialog).queryByText("Betala via banken")).toBeNull();
      cleanup();
      answers["GET /payments/availability"] = () =>
        json({ data: { available: true } });
      await show();
      await click("Visa betalningsuppgifter");
      await click("Betala via banken");
      expect(await screen.findByTestId("bank-payment")).toBeTruthy();
    });

    it("opens the payment asked for in the address once, through the bank where it can", async () => {
      window.history.replaceState(null, "", "/skattekonto?betala=1");
      await show();
      expect(screen.getByRole("dialog").textContent).toContain("5050-1055");
      expect(window.location.search).toBe("");
      cleanup();
      window.history.replaceState(null, "", "/skattekonto?betala=1");
      answers["GET /payments/availability"] = () =>
        json({ data: { available: true } });
      await show();
      expect(await screen.findByTestId("bank-payment")).toBeTruthy();
    });
  });

  describe("the rows", () => {
    it("stand in their bands with what sets each apart", async () => {
      tx.opening_balance_date = "2026-01-01";
      tx.upcoming = [row("u", UPCOMING)];
      tx.booked = [
        row("open", { belopp_skatteverket: 250 }),
        row("old", { transaktionsdatum: "2025-12-30" }),
        row("done", { journal_entry_id: "je1" }),
        row("twin", {
          match_suggestion: { voucher_series: "A", voucher_number: 7 },
        }),
        row("beslut", { ranteberakningsdatum: "2026-03-13" }),
      ];
      await show();
      expect(pageText()).toContain("Genomförda· 3 ej bokförda");
      expect(screen.queryByText("Förfallna")).toBeNull();
      expect(inRow("Händelse open").getByText("ej bokförd")).toBeTruthy();
      expect(
        inRow("Händelse old").getByText("ingår i ingående balans"),
      ).toBeTruthy();
      expect(
        inRow("Händelse done")
          .getByRole("link", { name: "Visa verifikat" })
          .getAttribute("href"),
      ).toBe("/bookkeeping/je1");
      expect(
        inRow("Händelse done").queryByRole("button", { name: "Bokför" }),
      ).toBeNull();
      expect(
        inRow("Händelse twin").getByText(/Möjlig dublett av A7/),
      ).toBeTruthy();
      expect(
        inRow("Händelse beslut").getByText(/ränta fr\.o\.m\./),
      ).toBeTruthy();
      expect(inRow("Händelse open").getByText(/^\+250/)).toBeTruthy();
    });

    it("open the booking, whose answer names the voucher", async () => {
      tx.booked = [row("a")];
      await show();
      await clickIn("Händelse a", "Bokför");
      expect((await screen.findByTestId("book")).textContent).toContain("a");
      await click("bokfört");
      expect(screen.getByText("Verifikat A12 skapades.")).toBeTruthy();
      expect(screen.queryByTestId("book")).toBeNull();
      expect(sent("GET", `${EXT}/skattekonto/saldo`)).toHaveLength(2);
    });

    it("go to the match with the company's own skattekonto, from the row or the booking", async () => {
      tx.skattekonto_account = "2012";
      tx.booked = [row("a")];
      await show();
      await clickIn("Händelse a", "Bokför");
      await screen.findByTestId("book");
      await click("till match");
      expect((await screen.findByTestId("match")).textContent).toBe("a 2012");
      expect(screen.queryByTestId("book")).toBeNull();
    });

    it("are ignored after a confirmation and brought back by Ångra", async () => {
      tx.booked = [row("a")];
      answers[`PATCH ${ignorePath("a")}`] = () => json({ data: {} });
      await show();
      await clickIn("Händelse a", "Ignorera");
      expect(sent("PATCH", ignorePath("a"))).toEqual([]);
      await act(async () => {
        fireEvent.click(
          within(screen.getByRole("dialog")).getByRole("button", {
            name: "Ignorera",
          }),
        );
      });
      await waitFor(() =>
        expect(screen.getByText("Händelsen ignorerad")).toBeTruthy(),
      );
      await click("Ångra");
      expect(sent("PATCH", ignorePath("a"))).toEqual([
        { is_ignored: true },
        { is_ignored: false },
      ]);
    });

    it("that are ignored stand behind a count, with a way back", async () => {
      tx.ignored = [row("i", { is_ignored: true })];
      tx.ignored_count = 1;
      answers[`PATCH ${ignorePath("i")}`] = () =>
        json({ error: "Raden finns inte" }, 404);
      await show();
      expect(pageText()).toContain("1 ignorerad händelse.");
      expect(screen.queryByText("Händelse i")).toBeNull();
      await click("Visa");
      await clickIn("Händelse i", "Återställ");
      expect(sent("PATCH", ignorePath("i"))).toEqual([{ is_ignored: false }]);
      expect(screen.getByText("Kunde inte återställa händelsen")).toBeTruthy();
    });

    it("are locked for a reader", async () => {
      access.canWrite = false;
      tx.booked = [row("a")];
      await show();
      for (const name of ["Ignorera", "Matcha", "Bokför"])
        expect(
          inRow("Händelse a")
            .getByRole("button", { name })
            .hasAttribute("disabled"),
        ).toBe(true);
      expect(screen.queryByRole("checkbox")).toBeNull();
    });
  });

  describe("several rows", () => {
    const tick = (text: string) =>
      act(async () => {
        fireEvent.click(
          screen.getByRole("checkbox", { name: `Markera ${text}` }),
        );
      });

    it("are ignored together, the ones refused counted", async () => {
      tx.booked = [row("a"), row("b")];
      answers[`PATCH ${ignorePath("a")}`] = () => json({ data: {} });
      answers[`PATCH ${ignorePath("b")}`] = () => json({}, 409);
      await show();
      await tick("Händelse a");
      await tick("Händelse b");
      await click("Ignorera 2");
      await act(async () => {
        fireEvent.click(
          within(screen.getByRole("dialog")).getByRole("button", {
            name: "Ignorera 2",
          }),
        );
      });
      await waitFor(() =>
        expect(screen.getByText("1 av 2 händelser ignorerades")).toBeTruthy(),
      );
      await click("Ångra");
      expect(sent("PATCH", ignorePath("a"))).toEqual([
        { is_ignored: true },
        { is_ignored: false },
      ]);
      expect(sent("PATCH", ignorePath("b"))).toHaveLength(1);
    });

    it("go to one verifikat in date order when every one is carried out", async () => {
      tx.upcoming = [row("u", UPCOMING)];
      tx.booked = [
        row("late"),
        row("early", { transaktionsdatum: "2026-10-01" }),
      ];
      await show();
      await tick("Händelse late");
      expect(screen.queryByText("Matcha mot verifikat")).toBeNull();
      await tick("Händelse early");
      await click("Matcha mot verifikat");
      expect((await screen.findByTestId("match")).textContent).toBe(
        "early,late 1630",
      );
      await tick("Händelse u");
      expect(screen.queryByText("Matcha mot verifikat")).toBeNull();
    });
  });

  it("offers to link the rows the books already hold", async () => {
    tx.booked = [row("a")];
    answers[
      "GET /reconciliation/accounts/skattekonto/items?bucket=proposed&limit=1"
    ] = () => json({ data: { total_count: 4 } });
    await show();
    expect(pageText()).toContain("4 händelser finns redan i bokföringen");
    await click("Koppla dem");
    expect(await screen.findByTestId("link-all")).toBeTruthy();
  });

  it("folds Skatteverket's own texts until asked for", async () => {
    await show();
    expect(screen.queryByText("Driftstopp på lördag.")).toBeNull();
    await click("Meddelande från Skatteverket (1)");
    expect(screen.getByText("Driftstopp på lördag.")).toBeTruthy();
  });
});
