// @vitest-environment jsdom

import { TooltipProvider } from "@fortknox/ui/components/tooltip-provider";
import { QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import type { ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  ReconcileVacationLiabilityDialog,
  VacationLiabilityMethodDialog,
} from "@/components/salary/VacationLiabilityConfirmDialog";
import {
  REMEASURE_AVGIFTER_LINE_TEXT,
  REMEASURE_LINE_TEXT,
} from "@/lib/salary/vacation-liability-plan";
import sv from "@/messages/sv.json";
import { makeQueryClient } from "@/providers/react-query";

/** Fortknox's own cases; Accounted has no test that renders these dialogs. */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));

// The account names' chart is a reference read of its own; the calls asserted here are the dialog's.
vi.mock("@/lib/reference-data/hooks", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/reference-data/hooks")>()),
  useAccounts: () => ({ accounts: [] }),
}));

const R = sv.reports;
const S = sv.settings_salary;

const PREVIEW = {
  as_of: "2026-10-31",
  would_post: true,
  computed_liability: 10000,
  computed_avgifter: 3142,
  difference_2920: 1000,
  difference_2940: 314.2,
  lines: [
    {
      account_number: "7090",
      debit_amount: 1000,
      credit_amount: 0,
      line_description: REMEASURE_LINE_TEXT,
      dimensions: { "1": "KS10" },
    },
    {
      account_number: "7519",
      debit_amount: 314.2,
      credit_amount: 0,
      line_description: REMEASURE_AVGIFTER_LINE_TEXT,
    },
    { account_number: "2920", debit_amount: 0, credit_amount: 1000 },
    { account_number: "2940", debit_amount: 0, credit_amount: 314.2 },
  ],
};

const ok = (preview: unknown, preview_token = "tok") =>
  new Response(JSON.stringify({ data: { preview, preview_token } }));
const refused = (error: unknown, status = 409) =>
  new Response(JSON.stringify({ error }), { status });
const sent = () =>
  apiFetch.mock.calls.map(([path, init]) => [path, JSON.parse(init.body)]);

function mount(node: ReactNode) {
  render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <QueryClientProvider client={makeQueryClient()}>
        <TooltipProvider>{node}</TooltipProvider>
      </QueryClientProvider>
    </IntlProvider>,
  );
}

beforeEach(() => apiFetch.mockReset());
afterEach(cleanup);

function mountReconcile() {
  const onDone = vi.fn();
  const onOpenChange = vi.fn();
  mount(
    <ReconcileVacationLiabilityDialog
      open
      onOpenChange={onOpenChange}
      asOf="2026-10-31"
      onDone={onDone}
    />,
  );
  return { onDone, onOpenChange };
}

describe("ReconcileVacationLiabilityDialog", () => {
  it("shows the verifikat of the dry run and commits it with the preview's token", async () => {
    apiFetch
      .mockResolvedValueOnce(ok(PREVIEW))
      .mockResolvedValueOnce(new Response(JSON.stringify({ data: {} })));
    const { onDone, onOpenChange } = mountReconcile();
    const book = await screen.findByRole("button", {
      name: R.ss_reconcile_confirm,
    });
    expect(screen.getByRole("dialog").textContent).toMatch(/13\s142/);
    // The cost line's dimension code tells it apart; the texts repeat the subject and are left out.
    expect(screen.getByText("KS10")).toBeTruthy();
    expect(screen.queryByText(REMEASURE_LINE_TEXT)).toBeNull();
    expect(screen.queryByText(REMEASURE_AVGIFTER_LINE_TEXT)).toBeNull();
    fireEvent.click(book);
    await waitFor(() => expect(onDone).toHaveBeenCalledOnce());
    expect(onOpenChange).toHaveBeenCalledWith(false);
    expect(sent()).toEqual([
      [
        "/salary/vacation-liability/reconcile",
        { as_of: "2026-10-31", dry_run: true },
      ],
      [
        "/salary/vacation-liability/reconcile",
        { as_of: "2026-10-31", preview_token: "tok" },
      ],
    ]);
  });

  it("offers no booking when the booked liability already matches", async () => {
    apiFetch.mockResolvedValueOnce(
      ok({ ...PREVIEW, would_post: false, lines: [] }),
    );
    mountReconcile();
    expect(await screen.findByText(R.ss_reconcile_nothing)).toBeTruthy();
    expect(
      screen.queryByRole("button", { name: R.ss_reconcile_confirm }),
    ).toBeNull();
  });

  it("shows the server's refusal of the dry run, and its own sentence when the request fails", async () => {
    apiFetch.mockResolvedValueOnce(
      refused({ code: "PERIOD_LOCKED", message: "Perioden är låst." }),
    );
    mountReconcile();
    await waitFor(() =>
      expect(screen.getByRole("dialog").textContent).toMatch(/låst/),
    );
    cleanup();
    apiFetch.mockRejectedValueOnce(new TypeError("Failed to fetch"));
    mountReconcile();
    expect(await screen.findByText(R.ss_reconcile_error)).toBeTruthy();
  });

  it("shows the fresh preview when the books moved, and commits that one", async () => {
    apiFetch
      .mockResolvedValueOnce(ok(PREVIEW))
      .mockResolvedValueOnce(
        refused({
          code: "PREVIEW_STALE",
          details: {
            preview: { ...PREVIEW, computed_liability: 20000 },
            preview_token: "fresh",
          },
        }),
      )
      .mockResolvedValueOnce(new Response(JSON.stringify({ data: {} })));
    const { onDone } = mountReconcile();
    fireEvent.click(
      await screen.findByRole("button", { name: R.ss_reconcile_confirm }),
    );
    expect((await screen.findByRole("alert")).textContent).toBe(
      R.ss_reconcile_stale,
    );
    expect(onDone).not.toHaveBeenCalled();
    expect(screen.getByRole("dialog").textContent).toMatch(/23\s142/);
    fireEvent.click(
      screen.getByRole("button", { name: R.ss_reconcile_confirm }),
    );
    await waitFor(() => expect(onDone).toHaveBeenCalledOnce());
    expect(sent()[2][1].preview_token).toBe("fresh");
  });
});

describe("VacationLiabilityMethodDialog", () => {
  function mountMethod(method: "accrual" | "remeasure") {
    const onDone = vi.fn();
    mount(
      <VacationLiabilityMethodDialog
        open
        onOpenChange={() => {}}
        method={method}
        onDone={onDone}
      />,
    );
    return onDone;
  }

  it("books the catch-up and switches when choosing to book at every run", async () => {
    apiFetch
      .mockResolvedValueOnce(ok({ method: "remeasure", catch_up: PREVIEW }))
      .mockResolvedValueOnce(new Response(JSON.stringify({ data: {} })));
    const onDone = mountMethod("remeasure");
    fireEvent.click(
      await screen.findByRole("button", {
        name: S.vacation_liability_book_and_switch,
      }),
    );
    await waitFor(() => expect(onDone).toHaveBeenCalledWith("remeasure"));
    expect(sent()[1]).toEqual([
      "/salary/vacation-liability/method",
      { method: "remeasure", preview_token: "tok" },
    ]);
  });

  it("only switches when nothing has to be booked, either way", async () => {
    apiFetch.mockResolvedValueOnce(ok({ method: "remeasure", catch_up: null }));
    mountMethod("remeasure");
    expect(
      await screen.findByText(S.vacation_liability_to_remeasure_nothing),
    ).toBeTruthy();
    expect(
      screen.getByRole("button", { name: S.vacation_liability_switch }),
    ).toBeTruthy();
    cleanup();
    apiFetch.mockResolvedValueOnce(ok({ method: "accrual", catch_up: null }));
    mountMethod("accrual");
    expect(
      await screen.findByText(S.vacation_liability_to_accrual),
    ).toBeTruthy();
  });
});
