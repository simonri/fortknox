// @vitest-environment jsdom

import { TooltipProvider } from "@fortknox/ui/components/tooltip";
import { QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { type ComponentType, type ReactNode, Suspense } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { PosDayJson } from "@/components/pos-sales/types";
import { Toaster } from "@/components/ui/toaster";
import sv from "@/messages/sv.json";
import { makeQueryClient } from "@/providers/react-query";
import { Route as KassaRoute } from "@/routes/_app/kassa";

/**
 * webshops.web.02 (no Accounted test renders the page or its dialog): the days a till delivered, "Hämta nu", the money
 * not yet in the bank, and a day booked from the dialog on the version shown.
 */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
const openApiFile = vi.hoisted(() => vi.fn(async () => ({ ok: true })));
vi.mock("@/lib/bookkeeping/api-file", () => ({ openApiFile }));
const access = vi.hoisted(() => ({ canWrite: true }));
vi.mock("@/lib/hooks/use-can-write", () => ({ useCanWrite: () => access }));
vi.mock("@tanstack/react-router", async (importOriginal) => {
  const actual =
    await importOriginal<typeof import("@tanstack/react-router")>();
  return {
    ...actual,
    Link: ({ to, children, ...rest }: { to: string; children: ReactNode }) => (
      <a href={to} {...rest}>
        {children}
      </a>
    ),
  };
});

const t = sv.pos_sales;

const DAY: PosDayJson = {
  id: "d1",
  connection_id: "c1",
  business_date: "2026-10-01",
  currency: "SEK",
  status: "ready",
  review_reasons: [],
  gross: 1120,
  net: 1000,
  vat: 120,
  tips: 30,
  receipt_count: 17,
  tenders: [
    { kind: "card", method: "visa", amount: 900, tips: 30, receiptCount: 12 },
    { kind: "cash", method: "cash", amount: 250, tips: 0, receiptCount: 5 },
  ],
  vat_groups: [{ ratePercent: 12, net: 1000, vat: 120, gross: 1120 }],
  raw_sha256: "sha-shown",
  fetched_at: "2026-10-02T04:00:00Z",
  changed_after_booking: false,
  journal_entry_id: null,
  booked_at: null,
};

const CONNECTION = {
  id: "c1",
  provider_name: "Kassan",
  venue_name: "Torget",
  status: "active",
  health: "ok",
  health_code: null,
};

const LINES = [
  {
    account_number: "1686",
    debit_amount: 1150,
    credit_amount: 0,
    line_description: "Kort",
  },
  {
    account_number: "3002",
    debit_amount: 0,
    credit_amount: 1150,
    line_description: "Försäljning",
  },
];

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status });
}

type Answers = {
  days?: PosDayJson[] | (() => Response);
  total?: number;
  connections?: Array<Record<string, unknown>>;
  clearing?: Record<string, unknown>;
  fetch?: () => Response;
  detail?: Record<string, unknown>;
  book?: () => Response;
};

function respond(answers: Answers) {
  apiFetch.mockImplementation(async (path: string) => {
    if (path.startsWith("/pos-sales/days?")) {
      if (typeof answers.days === "function") return answers.days();
      const days = answers.days ?? [];
      return json({ data: { days, total: answers.total ?? days.length } });
    }
    if (path === "/pos-sales/connections")
      return json({
        data: { connections: answers.connections ?? [CONNECTION] },
      });
    if (path === "/pos-sales/clearing-balance")
      return answers.clearing
        ? json({ data: answers.clearing })
        : json({}, 500);
    if (path === "/pos-sales/fetch" && answers.fetch) return answers.fetch();
    if (path.endsWith("/book") && answers.book) return answers.book();
    if (path === "/pos-sales/days/d1")
      return json({
        data: {
          day: {
            ...DAY,
            day: { discounts: 0, refunds: { count: 0, gross: 0 } },
          },
          connection: CONNECTION,
          reasons: [],
          acknowledgeable: false,
          proposal: { lines: LINES },
          ...answers.detail,
        },
      });
    throw new Error(`unexpected request: ${path}`);
  });
}

async function renderPage() {
  const Page = KassaRoute.options.component as ComponentType & {
    preload?: () => Promise<void>;
  };
  await Page.preload?.();
  return render(
    <QueryClientProvider client={makeQueryClient()}>
      <IntlProvider
        locale="sv"
        messages={sv}
        onError={() => {}}
        timeZone="Europe/Stockholm"
      >
        <TooltipProvider>
          <Suspense>
            <Page />
          </Suspense>
          <Toaster />
        </TooltipProvider>
      </IntlProvider>
    </QueryClientProvider>,
  );
}

const calls = (prefix: string) =>
  apiFetch.mock.calls.filter(([path]) => String(path).startsWith(prefix));

const bodyOf = (path: string) => JSON.parse(calls(path)[0][1].body);

async function openDay() {
  await renderPage();
  fireEvent.click(await screen.findByRole("button", { name: t.action_book }));
  return within(await screen.findByRole("dialog"));
}

afterEach(() => {
  cleanup();
  apiFetch.mockReset();
  openApiFile.mockClear();
  access.canWrite = true;
});

describe("/kassa", () => {
  it("lists a day with its payment split and where each day stands", async () => {
    respond({
      days: [
        DAY,
        { ...DAY, id: "d2", status: "needs_review" },
        { ...DAY, id: "d3", status: "booked", journal_entry_id: "je-1" },
        {
          ...DAY,
          id: "d4",
          journal_entry_id: "je-2",
          changed_after_booking: true,
        },
        { ...DAY, id: "d5", status: "empty", tenders: [], tips: 0 },
      ],
    });
    await renderPage();
    expect(await screen.findByText(t.status_ready)).toBeTruthy();
    const rows = screen.getAllByRole("row").slice(1);
    const cells = within(rows[0])
      .getAllByRole("cell")
      .map((c) => c.textContent?.replace(/\s/g, " "));
    expect(cells.slice(1, 8)).toEqual([
      expect.stringMatching(/^1 120/),
      expect.stringMatching(/^120/),
      expect.stringMatching(/^900/),
      "",
      expect.stringMatching(/^250/),
      expect.stringMatching(/^30/),
      "17",
    ]);
    expect(
      within(rows[1]).getByRole("button", { name: t.action_review }),
    ).toBeTruthy();
    expect(
      within(rows[2])
        .getByRole("link", { name: t.status_booked })
        .getAttribute("href"),
    ).toBe("/bookkeeping/je-1");
    expect(within(rows[3]).getByText(t.status_changed)).toBeTruthy();
    expect(within(rows[4]).getByText(t.status_empty)).toBeTruthy();
    for (const row of rows.slice(2))
      expect(
        within(row).queryByRole("button", { name: t.action_book }),
      ).toBeNull();
  });

  it("points a company without a till to the settings", async () => {
    respond({ connections: [] });
    await renderPage();
    expect(await screen.findByText(t.no_connection_title)).toBeTruthy();
    expect(
      screen
        .getByRole("link", { name: t.no_connection_action })
        .getAttribute("href"),
    ).toBe("/settings/pos");
    expect(screen.queryByRole("button", { name: t.fetch_now })).toBeNull();
  });

  it("shows a failed load as a failure with a retry", async () => {
    respond({ days: () => json({}, 500) });
    await renderPage();
    expect(await screen.findByText(t.load_failed)).toBeTruthy();
    respond({ days: [DAY] });
    fireEvent.click(screen.getByRole("button", { name: sv.common.retry }));
    expect(await screen.findByText(t.status_ready)).toBeTruthy();
  });

  it("pages past sixty days", async () => {
    respond({ days: [DAY], total: 61 });
    await renderPage();
    fireEvent.click(await screen.findByRole("button", { name: t.next }));
    await waitFor(() =>
      expect(calls("/pos-sales/days?").at(-1)?.[0]).toBe(
        "/pos-sales/days?limit=60&offset=60",
      ),
    );
  });

  it("says why a stuck connection needs a person, and what is not in the bank", async () => {
    respond({
      days: [DAY],
      connections: [
        {
          ...CONNECTION,
          health: "action_required",
          health_code: "CONNECTOR_POS_PROVIDER_ACCESS_DENIED",
        },
      ],
      clearing: {
        accounts: ["1686"],
        ledger_balance: 4200,
        unbooked_days: 2,
        unbooked_amount: 1800,
      },
    });
    await renderPage();
    expect(
      await screen.findByText(new RegExp(t.health_access_denied)),
    ).toBeTruthy();
    expect(
      screen.getByRole("link", { name: t.attn_fix }).getAttribute("href"),
    ).toBe("/settings/pos");
    const line = await screen.findByText(/4\s200/);
    expect(line.textContent).toMatch(/1686/);
    expect(line.textContent).toMatch(/1\s800/);
  });

  it("fetches now and reads the days and the clearing balance again", async () => {
    respond({
      days: [DAY],
      fetch: () =>
        json({
          data: { results: [{ status: "ok", fetched: ["2026-10-02"] }] },
        }),
    });
    await renderPage();
    fireEvent.click(await screen.findByRole("button", { name: t.fetch_now }));
    await waitFor(() => expect(calls("/pos-sales/days?")).toHaveLength(2));
    expect(bodyOf("/pos-sales/fetch")).toEqual({});
    expect(calls("/pos-sales/clearing-balance")).toHaveLength(2);
  });

  it("names the reason a fetch failed", async () => {
    respond({
      days: [DAY],
      fetch: () =>
        json({
          data: {
            results: [
              {
                status: "failed",
                fetched: [],
                errorCode: "CONNECTOR_RATE_LIMITED",
              },
            ],
          },
        }),
    });
    await renderPage();
    fireEvent.click(await screen.findByRole("button", { name: t.fetch_now }));
    expect(await screen.findByText(t.health_rate_limited)).toBeTruthy();
  });

  it("opens the day report and refetches one day from the row menu", async () => {
    respond({
      days: [DAY],
      fetch: () => json({ data: { results: [] } }),
    });
    await renderPage();
    await screen.findByText(t.status_ready);
    const trigger = () =>
      within(screen.getAllByRole("row")[1]).getAllByRole("button").at(-1)!;
    fireEvent.pointerDown(trigger(), { button: 0, ctrlKey: false });
    fireEvent.click(
      await screen.findByRole("menuitem", { name: t.view_report }),
    );
    expect(openApiFile).toHaveBeenCalledWith("/pos-sales/days/d1/report", {
      newTab: true,
    });
    await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
    fireEvent.pointerDown(trigger(), { button: 0, ctrlKey: false });
    fireEvent.click(
      await screen.findByRole("menuitem", { name: t.action_refetch }),
    );
    await waitFor(() =>
      expect(bodyOf("/pos-sales/fetch")).toEqual({
        business_dates: ["2026-10-01"],
        connection_id: "c1",
      }),
    );
  });

  it("gives a viewer nothing to book or fetch", async () => {
    access.canWrite = false;
    respond({ days: [DAY] });
    await renderPage();
    await screen.findByText(t.status_ready);
    expect(screen.queryByRole("button", { name: t.action_book })).toBeNull();
    expect(screen.queryByRole("button", { name: t.fetch_now })).toBeNull();
  });
});

describe("PosDayDialog", () => {
  it("books the version of the day shown, then closes and reads the list again", async () => {
    respond({
      days: [DAY],
      book: () => json({ data: { voucher_series: "K", voucher_number: 7 } }),
    });
    const dialog = await openDay();
    expect(await dialog.findByText("1686")).toBeTruthy();
    fireEvent.click(dialog.getByRole("link", { name: t.view_report }));
    expect(openApiFile).toHaveBeenCalledWith("/pos-sales/days/d1/report", {
      newTab: true,
    });
    fireEvent.click(dialog.getByRole("button", { name: t.book_button }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(bodyOf("/pos-sales/days/d1/book")).toEqual({
      expected_raw_sha256: "sha-shown",
    });
    expect(await screen.findByText(/K7/)).toBeTruthy();
    expect(calls("/pos-sales/days?")).toHaveLength(2);
  });

  it("asks for an acknowledgement when only the till's own issues remain", async () => {
    respond({
      days: [DAY],
      detail: {
        reasons: [
          {
            code: "provider_issue",
            params: { code: "x" },
            message: "Kvitto saknas",
          },
        ],
        acknowledgeable: true,
      },
      book: () => json({ data: {} }),
    });
    const dialog = await openDay();
    expect(await dialog.findByText("Kvitto saknas")).toBeTruthy();
    const book = dialog.getByRole("button", { name: t.book_button });
    expect((book as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(dialog.getByRole("checkbox"));
    fireEvent.click(book);
    await waitFor(() =>
      expect(bodyOf("/pos-sales/days/d1/book")).toEqual({
        expected_raw_sha256: "sha-shown",
        acknowledge_issues: true,
      }),
    );
  });

  it("never books a day a mapping blocks, and points to the settings", async () => {
    respond({
      days: [DAY],
      detail: {
        reasons: [{ code: "not_balanced", params: { difference: 5 } }],
      },
    });
    const dialog = await openDay();
    expect(await dialog.findByText(t.review_blocking)).toBeTruthy();
    expect(
      dialog.getByRole("link", { name: t.fix_mapping }).getAttribute("href"),
    ).toBe("/settings/pos");
    expect(
      (dialog.getByRole("button", { name: t.book_button }) as HTMLButtonElement)
        .disabled,
    ).toBe(true);
  });

  it("reads the day again when a newer fetch changed it", async () => {
    respond({
      days: [DAY],
      book: () =>
        json(
          { error: { code: "POS_DAY_CHANGED", message: "Dagen har ändrats" } },
          409,
        ),
    });
    const dialog = await openDay();
    await dialog.findByText("1686");
    fireEvent.click(dialog.getByRole("button", { name: t.book_button }));
    await waitFor(() =>
      expect(
        apiFetch.mock.calls.filter(([p]) => p === "/pos-sales/days/d1"),
      ).toHaveLength(2),
    );
    expect(await screen.findByText(t.book_failed)).toBeTruthy();
    expect(screen.getByRole("dialog")).toBeTruthy();
  });

  it("links a booked day to its verifikat instead of booking it", async () => {
    const booked = {
      ...DAY,
      status: "booked",
      journal_entry_id: "je-1",
      day: { discounts: 0, refunds: { count: 0, gross: 0 } },
    };
    respond({ days: [DAY], detail: { day: booked } });
    const dialog = await openDay();
    expect(
      (await dialog.findByRole("link", { name: t.open_voucher })).getAttribute(
        "href",
      ),
    ).toBe("/bookkeeping/je-1");
    expect(dialog.queryByRole("button", { name: t.book_button })).toBeNull();
  });
});
