// @vitest-environment jsdom
// Fortknox: Accounted has no test of the view. These cover the statements, the eligibility confirmation, what a save
// sends, when the PDF is offered, and a refused year against a failed load.
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ForenklatArsbokslut } from "@/lib/bokslut/forenklat-arsbokslut/types";
import sv from "@/messages/sv.json";
import { ForenklatArsbokslutView } from "./ForenklatArsbokslutView";

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
const openApiFile = vi.hoisted(() => vi.fn());
vi.mock("@/lib/bookkeeping/api-file", () => ({ openApiFile }));
const toast = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast }),
}));
const state = vi.hoisted(() => ({
  canWrite: true,
  scope: { periodId: "p1" as string | null, ready: true },
}));
vi.mock("@/lib/hooks/use-can-write", () => ({
  useCanWrite: () => ({ canWrite: state.canWrite }),
}));
vi.mock("@/components/providers/FiscalScopeProvider", () => ({
  useFiscalScope: () => state.scope,
  useUrlFiscalPeriod: () => null,
}));
vi.mock("@/components/ui/empty-state", () => ({
  EmptyNoFiscalYear: () => <p>inget räkenskapsår</p>,
  EmptyState: ({ title }: { title: string }) => <p>{title}</p>,
  LoadError: ({ title, onRetry }: { title: string; onRetry: () => void }) => (
    <button type="button" onClick={onRetry}>
      retry: {title}
    </button>
  ),
}));
vi.mock("@tanstack/react-router", () => ({
  Link: ({
    to,
    search,
    children,
  }: {
    to: string;
    search: { period: string };
    children: React.ReactNode;
  }) => <a href={`${to}?period=${search.period}`}>{children}</a>,
}));
vi.mock("@fortknox/ui/components/page-header", () => ({
  PageHeader: ({
    title,
    action,
  }: {
    title: string;
    action: React.ReactNode;
  }) => (
    <header>
      <h1>{title}</h1>
      {action}
    </header>
  ),
}));

const strings = sv.forenklat_arsbokslut;
const BASE = "/bookkeeping/fiscal-periods/p1/forenklat-arsbokslut";
const none = { current: 0, previous: null };

const REPORT: ForenklatArsbokslut = {
  regelverk: "BFNAR 2010:1",
  company: { name: "Föreningen", org_number: "802400-0000" },
  fiscal_period: {
    fiscal_period_id: "p1",
    name: "2025",
    period_start: "2025-01-01",
    period_end: "2025-12-31",
    is_closed: true,
  },
  previous_period: null,
  resultatrakning: [
    {
      kind: "rubrik",
      key: "r",
      label: "Intäkter",
      current: null,
      previous: null,
    },
    {
      kind: "post",
      key: "m",
      label: "Medlemsavgifter",
      current: 1234.5,
      previous: null,
      accounts: [
        {
          account_number: "3901",
          account_name: "Avgifter",
          current: 1234.5,
          previous: null,
        },
      ],
    },
  ],
  balansrakning: [],
  totals: {
    aretsOverUnderskott: none,
    summaTillgangar: none,
    summaEgetKapitalOchSkulder: none,
    nettoomsattning: none,
  },
  eligibility: { confirmed: false, confirmed_at: null },
  notes: null,
  signatories: [{ name: "Ada", role: null }],
  blockers: [],
  warnings: [],
};

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });
const serve = (report: Partial<ForenklatArsbokslut> = {}) =>
  apiFetch.mockImplementation(async (_path: string, init?: RequestInit) =>
    json({ data: init?.method === "PATCH" ? {} : { ...REPORT, ...report } }),
  );
const patched = () =>
  apiFetch.mock.calls
    .filter(([, init]) => init?.method === "PATCH")
    .map(([path, init]) => [path, JSON.parse(init.body)]);

const mount = (periodId: string | null = "p1") =>
  render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <ForenklatArsbokslutView periodId={periodId} />
    </IntlProvider>,
  );
const button = (name: string) =>
  screen.getByRole("button", { name }) as HTMLButtonElement;

beforeEach(() => {
  state.canWrite = true;
  state.scope = { periodId: "p1", ready: true };
  serve();
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("ForenklatArsbokslutView", () => {
  it("shows the statements with the accounts behind a post, and the way back to the year", async () => {
    mount();
    const post = await screen.findByText("Medlemsavgifter");
    expect(post.title).toBe("3901 Avgifter");
    expect(
      post.closest("tr")?.lastElementChild?.textContent?.replace(/\s/g, " "),
    ).toContain("1 234,50");
    expect(screen.getByText(strings.empty_statement)).toBeTruthy();
    expect(screen.getByText(strings.checks_ok)).toBeTruthy();
    expect(
      screen.getByRole("link", { name: strings.back }).getAttribute("href"),
    ).toBe("/bookkeeping/year-end?period=p1");
  });

  it("confirms the conditions only when all three are ticked", async () => {
    mount();
    await screen.findByText("Medlemsavgifter");
    expect(button(strings.eligibility_confirm).disabled).toBe(true);
    for (const box of screen.getAllByRole("checkbox")) fireEvent.click(box);
    fireEvent.click(button(strings.eligibility_confirm));
    await waitFor(() =>
      expect(patched()).toEqual([[BASE, { eligibility_confirmed: true }]]),
    );
  });

  it("saves the note and the signatories, leaving out an unnamed one", async () => {
    mount();
    await screen.findByText("Medlemsavgifter");
    expect(button(strings.save).disabled).toBe(true);
    fireEvent.click(button(strings.signatory_add));
    fireEvent.change(screen.getAllByLabelText(strings.signatory_role)[0], {
      target: { value: " Ordförande " },
    });
    fireEvent.change(screen.getByPlaceholderText(strings.notes_placeholder), {
      target: { value: "  " },
    });
    fireEvent.click(button(strings.save));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith({ title: strings.saved }),
    );
    expect(patched()).toEqual([
      [
        BASE,
        { notes: null, signatories: [{ name: "Ada", role: "Ordförande" }] },
      ],
    ]);
  });

  it("opens the PDF in a new tab and says why when it is refused", async () => {
    openApiFile.mockResolvedValue({ ok: false, status: 500, body: null });
    mount();
    await screen.findByText("Medlemsavgifter");
    fireEvent.click(button(strings.download_pdf));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        expect.objectContaining({
          title: sv.reports.pdf_download_failed_title,
          variant: "destructive",
        }),
      ),
    );
    expect(openApiFile).toHaveBeenCalledWith(`${BASE}/pdf`, { newTab: true });
  });

  it("does not offer the PDF while something blocks it", async () => {
    serve({
      blockers: [{ code: "YEAR_NOT_CLOSED", message: "Året är inte avslutat" }],
    });
    mount();
    expect(await screen.findByText("Året är inte avslutat")).toBeTruthy();
    expect(button(strings.download_pdf).disabled).toBe(true);
    expect(screen.queryByText(strings.checks_ok)).toBeNull();
  });

  it("tells a year without a förenklat årsbokslut from a failed load", async () => {
    const refused = (status: number) =>
      apiFetch.mockResolvedValue(
        json({ error: { code: "NOPE", message: "Bara föreningar" } }, status),
      );
    refused(400);
    mount();
    await waitFor(() => expect(apiFetch).toHaveBeenCalled());
    await waitFor(() =>
      expect(document.querySelector("header + p")).toBeTruthy(),
    );
    expect(screen.queryByRole("button", { name: /^retry/ })).toBeNull();
    cleanup();
    refused(503);
    mount();
    serve();
    fireEvent.click(await screen.findByRole("button", { name: /^retry/ }));
    expect(await screen.findByText("Medlemsavgifter")).toBeTruthy();
  });

  it("says so when no year has begun, and loads nothing", () => {
    state.scope = { periodId: null, ready: true };
    mount(null);
    expect(screen.getByText("inget räkenskapsår")).toBeTruthy();
    expect(apiFetch).not.toHaveBeenCalled();
  });
});
