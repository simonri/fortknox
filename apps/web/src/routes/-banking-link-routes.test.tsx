// @vitest-environment jsdom
import { QueryClientProvider } from "@tanstack/react-query";
import { createMemoryHistory, createRouter } from "@tanstack/react-router";
import { act, cleanup, render, screen } from "@testing-library/react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ListPageSkeleton } from "@/components/common/ListPageSkeleton";
import sv from "@/messages/sv.json";
import { makeQueryClient } from "@/providers/react-query";
import { Route as RootRoute } from "@/routes/__root";
import { Route as PaymentsRoute } from "@/routes/_app/payments";
import { Route as BetalaRoute } from "@/routes/betala/$token";
import { Route as KopplaRoute } from "@/routes/koppla/$token";
import { routeTree } from "@/routeTree.gen";

/**
 * banking.web.08 (no Accounted test renders these pages): Betalningar's route, and the two public link pages with
 * each branch their server components had, from GET /koppla/{token}/page and GET /betala/{token}/page.
 */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));

// The pages behind the links have their own suites (bank-feed-surfaces.test.tsx) or are not ported yet.
vi.mock("@/components/bank-feed/SignatoryConnectPage", () => ({
  SignatoryConnectPage: (props: object) => (
    <pre data-testid="page">{JSON.stringify(props)}</pre>
  ),
}));
vi.mock("@/components/payments/PaymentOrdersPage", () => ({
  PaymentOrdersPage: () => <p>Betalningar</p>,
}));
vi.mock("@/components/payments/PaymentSigningLinkPage", () => ({
  PaymentSigningLinkPage: (props: object) => (
    <pre data-testid="page">{JSON.stringify(props)}</pre>
  ),
}));

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });
const shown = async () =>
  JSON.parse((await screen.findByTestId("page")).textContent ?? "");

async function renderLink(
  Route: typeof KopplaRoute | typeof BetalaRoute,
  token: string,
) {
  vi.spyOn(Route, "useParams").mockReturnValue({ token } as never);
  const Page = Route.options.component as React.ComponentType & {
    preload?: () => Promise<unknown>;
  };
  await Page.preload?.();
  await act(async () => {
    render(
      <QueryClientProvider client={makeQueryClient()}>
        <IntlProvider locale="sv" messages={sv}>
          <Page />
        </IntlProvider>
      </QueryClientProvider>,
    );
  });
}

beforeEach(() => apiFetch.mockReset());
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("/payments", () => {
  it("shows Betalningar with the list silhouette while it loads", async () => {
    const Page = PaymentsRoute.options.component as React.ComponentType & {
      preload?: () => Promise<unknown>;
    };
    await Page.preload?.();
    await act(async () => {
      render(<Page />);
    });
    expect(await screen.findByText("Betalningar")).toBeTruthy();
    expect(PaymentsRoute.options.pendingComponent).toBe(ListPageSkeleton);
  });
});

describe.each([
  ["/koppla/$token", KopplaRoute, "Koppla banken"],
  ["/betala/$token", BetalaRoute, "Signera betalningar"],
] as const)("%s", (path, Route, title) => {
  it("is a public page, never indexed", async () => {
    const router = createRouter({ routeTree, history: createMemoryHistory() });
    expect(router.routesByPath[path].parentRoute).toBe(RootRoute);
    const head = await (
      Route.options.head as unknown as () => { meta: unknown[] }
    )();
    expect(head.meta).toEqual([
      { title },
      { name: "robots", content: "noindex, nofollow" },
    ]);
  });

  it("says that a link that opens nothing is no longer valid", async () => {
    apiFetch.mockResolvedValue(json({ error: { code: "NOT_FOUND" } }, 404));
    await renderLink(Route, "a/b");
    expect(
      await screen.findByRole("heading", {
        name: "Länken är inte längre giltig",
      }),
    ).toBeTruthy();
    expect(apiFetch.mock.calls[0][0]).toBe(
      `${path.replace("$token", "a%2Fb")}/page`,
    );
  });
});

describe("/koppla/$token", () => {
  it("says when the company is not switched on", async () => {
    apiFetch.mockResolvedValue(json({ data: { status: "not_switched_on" } }));
    await renderLink(KopplaRoute, "tok");
    expect(
      await screen.findByRole("heading", {
        name: "Bankkoppling med BankID är inte påslagen",
      }),
    ).toBeTruthy();
  });

  it("hands the described link to the signatory page", async () => {
    apiFetch.mockResolvedValue(
      json({
        data: {
          status: "ok",
          company_name: "Bolaget AB",
          requester: "Byrån",
          sole_trader: true,
          mode: "switch",
          bic: "ESSESESS",
          replace: { connection_id: "conn-1", bank_name: "SEB" },
          offer_payments: true,
        },
      }),
    );
    await renderLink(KopplaRoute, "tok");
    expect(await shown()).toEqual({
      token: "tok",
      companyName: "Bolaget AB",
      requester: "Byrån",
      soleTrader: true,
      mode: "switch",
      bic: "ESSESESS",
      replace: { connectionId: "conn-1", bankName: "SEB" },
      offerPayments: true,
    });
  });
});

describe("/betala/$token", () => {
  it("says when the company may not pay through the bank", async () => {
    apiFetch.mockResolvedValue(json({ data: { status: "not_switched_on" } }));
    await renderLink(BetalaRoute, "tok");
    expect(
      await screen.findByRole("heading", {
        name: "Betalningar via banken är inte påslagna",
      }),
    ).toBeTruthy();
  });

  it("hands the basket to the signing page", async () => {
    apiFetch.mockResolvedValue(
      json({ data: { status: "ok", link: { state: "ready" } } }),
    );
    await renderLink(BetalaRoute, "tok");
    expect(await shown()).toEqual({
      token: "tok",
      initial: { state: "ready" },
    });
  });
});
