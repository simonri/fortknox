// @vitest-environment jsdom
import { QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { type ComponentType, type ReactNode, Suspense } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import sv from "@/messages/sv.json";
import { makeQueryClient } from "@/providers/react-query";
import { Route as DisposeRoute } from "@/routes/_app/assets/$id/dispose";
import { Route as AssetsRoute } from "@/routes/_app/assets/index";

/**
 * assets.delta.01 (no Accounted test renders these pages): the register shows mark as not depreciated and a component
 * asset by its count, locks its writes for a viewer and offers a retry after a failed read; the dispose page tells a
 * missing asset (404) from a failed read, and books a sale on the company's payment account.
 */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));

const state = vi.hoisted(() => ({ canWrite: true }));
vi.mock("@/lib/hooks/use-can-write", () => ({
  useCanWrite: () => ({ canWrite: state.canWrite }),
}));

const router = vi.hoisted(() => ({
  push: vi.fn(),
  replace: vi.fn(),
  refresh: vi.fn(),
}));
vi.mock("@/lib/navigation/app-router", () => ({ useAppRouter: () => router }));

const periods = vi.hoisted(() => [
  {
    id: "p1",
    name: "Allt",
    period_start: "2000-01-01",
    period_end: "2999-12-31",
    is_closed: false,
    locked_at: null,
  },
]);
vi.mock("@/lib/reference-data/hooks", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/reference-data/hooks")>()),
  useFiscalPeriods: () => ({ periods }),
  usePaymentBankLedger: () => "1940",
}));
vi.mock("@tanstack/react-router", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@tanstack/react-router")>()),
  Link: ({ to, children }: { to: string; children: ReactNode }) => (
    <a href={to}>{children}</a>
  ),
}));

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status });
}

const ASSET = {
  id: "a1",
  name: "Svarv",
  category: "machinery",
  acquisition_date: "2015-01-01",
  acquisition_cost: 100000,
  useful_life_months: 60,
  bas_asset_account: "1210",
  bas_accumulated_account: "1219",
  bas_expense_account: "7831",
  disposed_at: null,
  k3_components: null,
  deletable: true,
};

async function renderPage(Page: ComponentType | undefined) {
  if (!Page) throw new Error("no component");
  await (Page as { preload?: () => Promise<void> }).preload?.();
  return render(
    <QueryClientProvider client={makeQueryClient()}>
      <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
        <Suspense>
          <Page />
        </Suspense>
      </IntlProvider>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  state.canWrite = true;
  apiFetch.mockReset();
  vi.spyOn(DisposeRoute, "useParams").mockReturnValue({ id: "a1" } as never);
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("/assets", () => {
  it("shows mark as not depreciated and a component asset by its component count", async () => {
    apiFetch.mockResolvedValue(
      json({
        data: [
          { ...ASSET, id: "a2", category: "land", useful_life_months: 0 },
          {
            ...ASSET,
            id: "a3",
            k3_components: [{ name: "Stomme" }, { name: "Tak" }],
          },
        ],
      }),
    );
    await renderPage(AssetsRoute.options.component);
    expect(await screen.findByText("Mark")).toBeTruthy();
    expect(screen.getByText("Skrivs inte av")).toBeTruthy();
    expect(screen.getByText("2 komponenter")).toBeTruthy();
  });

  it("offers a retry after a failed read and shows the register once it succeeds", async () => {
    apiFetch.mockResolvedValueOnce(json({}, 500));
    apiFetch.mockResolvedValueOnce(json({ data: [ASSET] }));
    await renderPage(AssetsRoute.options.component);
    fireEvent.click(await screen.findByRole("button", { name: "Försök igen" }));
    expect(await screen.findByText("Svarv")).toBeTruthy();
  });

  it("locks the writes for a viewer", async () => {
    state.canWrite = false;
    apiFetch.mockResolvedValue(json({ data: [ASSET] }));
    await renderPage(AssetsRoute.options.component);
    await screen.findByText("Svarv");
    for (const name of [
      sv.assets.new_asset,
      sv.assets.action_dispose,
      sv.assets.action_delete,
    ]) {
      const button = screen.getByRole("button", { name });
      expect((button as HTMLButtonElement).disabled).toBe(true);
    }
  });
});

describe("/assets/$id/dispose", () => {
  it("answers a missing asset with not found and no retry", async () => {
    apiFetch.mockResolvedValue(json({ error: {} }, 404));
    await renderPage(DisposeRoute.options.component);
    expect(await screen.findByText(sv.assets.disposal.not_found)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Försök igen" })).toBeNull();
  });

  it("answers any other refusal as a failed read with a retry", async () => {
    apiFetch.mockResolvedValueOnce(json({ error: {} }, 500));
    apiFetch.mockResolvedValueOnce(json({ data: ASSET }));
    await renderPage(DisposeRoute.options.component);
    expect(screen.queryByText(sv.assets.disposal.not_found)).toBeNull();
    fireEvent.click(await screen.findByRole("button", { name: "Försök igen" }));
    expect(await screen.findAllByText("Svarv")).not.toHaveLength(0);
  });

  it("splits the VAT to the öre and books on the company's payment account", async () => {
    apiFetch.mockImplementation(async (_path: string, init?: RequestInit) =>
      init?.method === "POST" ? json({ data: {} }) : json({ data: ASSET }),
    );
    await renderPage(DisposeRoute.options.component);
    fireEvent.change(
      await screen.findByLabelText(sv.assets.disposal.proceeds_label),
      { target: { value: "125 000,50" } },
    );
    expect(screen.getByText(/25\s000,10/)).toBeTruthy();
    expect(screen.getByText(/100\s000,40/)).toBeTruthy();
    fireEvent.click(
      screen.getByRole("button", { name: sv.assets.disposal.submit }),
    );
    await waitFor(() => expect(router.push).toHaveBeenCalledWith("/assets"));
    const post = apiFetch.mock.calls.find(
      ([, init]) => init?.method === "POST",
    );
    expect(JSON.parse(post?.[1].body)).toMatchObject({
      disposed_proceeds: 125000.5,
      proceeds_account: "1940",
      vat_treatment: "standard_25",
      fiscal_period_id: "p1",
    });
  });
});
