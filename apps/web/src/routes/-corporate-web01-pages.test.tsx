// @vitest-environment jsdom
import { QueryClientProvider } from "@tanstack/react-query";
import { createMemoryHistory, createRouter } from "@tanstack/react-router";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { Component, type ComponentType, type ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import sv from "@/messages/sv.json";
import { makeQueryClient } from "@/providers/react-query";
import { Route as RootRoute } from "@/routes/__root";
import { Route as OwnerTaxRoute } from "@/routes/_app/bolaget/agarskatt";
import { Route as ShareRegisterRoute } from "@/routes/_app/bolaget/aktiebok";
import { Route as AgreementsRoute } from "@/routes/_app/bolaget/avtal";
import { Route as OverviewRoute } from "@/routes/_app/bolaget/index";
import { Route as CapitalRoute } from "@/routes/_app/bolaget/kapital";
import { Route as MeetingsRoute } from "@/routes/_app/bolaget/moten";
import { Route as BoardRoute } from "@/routes/_app/bolaget/styrelse";
import { Route as CommitmentsRoute } from "@/routes/_app/commitments";
import { Route as SigneringRoute } from "@/routes/_app/signering/$signerId";
import { Route as SigneraRoute } from "@/routes/signera/$token";
import { Route as StartaBolagRoute } from "@/routes/starta-bolag";
import { Route as VerifieraRoute } from "@/routes/verifiera";
import { routeTree } from "@/routeTree.gen";

/**
 * Port of Accounted's src/app/(dashboard)/bolaget/__tests__/pages.test.ts (6 cases; BOLAGET_COMPANY_IDS arrives as the
 * dashboard context's navGate), and the branches of the signing, formation and verification pages, which no Accounted
 * test renders.
 */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
const redirect = vi.hoisted(() => vi.fn());
vi.mock("@/lib/navigation/redirect", () => ({ useReplaceRedirect: redirect }));
const state = vi.hoisted(() => ({
  context: null as unknown,
  auth: { isLoading: false, isAuthenticated: true },
}));
vi.mock("@/lib/dashboard/query", () => ({
  dashboardContextQuery: () => ({
    queryKey: ["dashboard-context"],
    queryFn: async () => state.context,
  }),
}));
vi.mock("@/providers/auth", () => ({ useAuth: () => state.auth }));

const shownPage = vi.hoisted(() => (name: string) => (props: object) => (
  <pre data-testid="page">{JSON.stringify({ name, ...props })}</pre>
));
vi.mock("@/components/bolaget/BolagetOverview", () => ({
  BolagetOverview: shownPage("overview"),
}));
vi.mock("@/components/bolaget/ShareRegister", () => ({
  ShareRegister: shownPage("owners"),
}));
vi.mock("@/components/bolaget/BoardAndSignatories", () => ({
  BoardAndSignatories: shownPage("board"),
}));
vi.mock("@/components/bolaget/MeetingsRegister", () => ({
  MeetingsRegister: shownPage("meetings"),
}));
vi.mock("@/components/bolaget/CapitalEvents", () => ({
  CapitalEvents: shownPage("capital"),
}));
vi.mock("@/components/bolaget/OwnerTax", () => ({
  OwnerTax: shownPage("owner_tax"),
}));
vi.mock("@/components/commitments/CommitmentsRegister", () => ({
  CommitmentsRegister: shownPage("agreements"),
}));
vi.mock("@/components/signing/SigningPage", () => ({
  SigningPage: shownPage("signing"),
}));
vi.mock("@/components/signing/VerifyPage", () => ({
  VerifyPage: shownPage("verify"),
}));
vi.mock("@/components/formation/FormationFlow", () => ({
  FormationFlow: shownPage("formation"),
}));
vi.mock("@/components/auth/SessionTimeoutController", () => ({
  SessionTimeoutController: () => <i data-testid="timeout" />,
}));
vi.mock("@/components/legal/LegalAcceptanceGate", () => ({
  LegalAcceptanceGate: (props: object) => (
    <pre data-testid="acceptance">{JSON.stringify(props)}</pre>
  ),
}));

/** What the page threw: notFound() reaches the router as an object with isNotFound. */
class Catch extends Component<{ children: ReactNode }, { error: unknown }> {
  override state = { error: null as unknown };
  static getDerivedStateFromError(error: unknown) {
    return { error };
  }
  override render() {
    const { error } = this.state;
    if (!error) return this.props.children;
    return (
      <p>
        {(error as { isNotFound?: boolean }).isNotFound ? "404" : String(error)}
      </p>
    );
  }
}

async function show(route: { options: { component?: unknown } }) {
  const Page = route.options.component as ComponentType & {
    preload?: () => Promise<unknown>;
  };
  await Page.preload?.();
  await act(async () => {
    render(
      <QueryClientProvider client={makeQueryClient()}>
        <IntlProvider locale="sv" messages={sv}>
          <Catch>
            <Page />
          </Catch>
        </IntlProvider>
      </QueryClientProvider>,
    );
  });
}

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });
const page = async () =>
  JSON.parse((await screen.findByTestId("page")).textContent ?? "");
const gate = (entityType: string, rollout: boolean, registers = rollout) => ({
  navGate: {
    entityType,
    bolagetEnabled: registers,
    bolagetMoneyEnabled: rollout,
    commitmentsEnabled: rollout,
  },
});

beforeEach(() => {
  vi.clearAllMocks();
  apiFetch.mockReset();
  vi.spyOn(console, "error").mockImplementation(() => {});
  state.context = gate("aktiebolag", true);
  state.auth = { isLoading: false, isAuthenticated: true };
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("/bolaget, the overview", () => {
  it("answers 404 outside the rollout", async () => {
    state.context = gate("aktiebolag", false);
    await show(OverviewRoute);
    expect(await screen.findByText("404")).toBeTruthy();
  });

  it("answers 404 without an active company", async () => {
    state.context = { shell: "no_company" };
    await show(OverviewRoute);
    expect(await screen.findByText("404")).toBeTruthy();
  });

  it("renders for an aktiebolag in the rollout, with every half open", async () => {
    await show(OverviewRoute);
    expect((await page()).access).toEqual({
      registers: true,
      money: true,
      agreements: true,
    });
    expect(screen.queryByText("404")).toBeNull();
  });

  it("renders for a form without an aktiebok in the rollout, with Avtal only", async () => {
    state.context = gate("enskild_firma", true);
    await show(OverviewRoute);
    expect((await page()).access).toEqual({
      registers: false,
      money: false,
      agreements: true,
    });
  });
});

describe("/bolaget/avtal and the old /commitments", () => {
  it("both answer 404 outside the rollout", async () => {
    state.context = gate("aktiebolag", false);
    await show(AgreementsRoute);
    expect(await screen.findByText("404")).toBeTruthy();
    cleanup();
    await show(CommitmentsRoute);
    expect(await screen.findByText("404")).toBeTruthy();
    expect(redirect).not.toHaveBeenCalledWith("/bolaget/avtal");
  });

  it("renders the Avtal tab, and sends an old /commitments link there", async () => {
    await show(AgreementsRoute);
    expect((await page()).name).toBe("agreements");
    cleanup();
    await show(CommitmentsRoute);
    await waitFor(() =>
      expect(redirect).toHaveBeenLastCalledWith("/bolaget/avtal"),
    );
  });
});

describe.each([
  ["owners", ShareRegisterRoute, "registers"],
  ["board", BoardRoute, "registers"],
  ["meetings", MeetingsRoute, "money"],
  ["capital", CapitalRoute, "money"],
  ["owner_tax", OwnerTaxRoute, "money"],
] as const)("the %s register", (name, route, half) => {
  it("opens in the rollout, for a form that keeps an aktiebok", async () => {
    await show(route);
    expect((await page()).name).toBe(name);
    cleanup();
    state.context = gate("enskild_firma", true);
    await show(route);
    expect(await screen.findByText("404")).toBeTruthy();
  });

  it(`${half === "registers" ? "opens" : "stays shut"} for a company set up from a formation alone`, async () => {
    state.context = gate("aktiebolag", false, true);
    await show(route);
    if (half === "registers") expect((await page()).name).toBe(name);
    else expect(await screen.findByText("404")).toBeTruthy();
  });
});

describe("/signering/$signerId", () => {
  beforeEach(() => {
    vi.spyOn(SigneringRoute, "useParams").mockReturnValue({
      signerId: "s-1",
    } as never);
  });
  const answer = (fiscal_period_id: string | null) =>
    json({ data: { initial: { request: {} }, fiscal_period_id } });

  it("opens the member's signing, with no next step for an ordinary document", async () => {
    apiFetch.mockResolvedValue(answer(null));
    await show(SigneringRoute);
    expect(await page()).toEqual({
      name: "signing",
      basePath: "/signing/me/s-1",
      initial: { request: {} },
      variant: "member",
      nextStep: null,
    });
    expect(apiFetch.mock.calls[0][0]).toBe("/signing/me/s-1/page");
  });

  it("points a board member on to the årsstämma of the annual report", async () => {
    apiFetch.mockResolvedValue(answer("fp-1"));
    await show(SigneringRoute);
    expect((await page()).nextStep).toEqual({
      body: sv.signing_page.ar_next_body,
      href: "/bookkeeping/year-end/arsredovisning?period=fp-1#ar-step-agm",
      label: "Till årsredovisningen",
    });
  });

  it("says when the signing waits for someone else, and 404s for an unknown one", async () => {
    apiFetch.mockResolvedValue(
      json({ error: { code: "SIGNING_NOT_SIGNER" } }, 403),
    );
    await show(SigneringRoute);
    expect(
      await screen.findByText(sv.signing_page.member_not_signer_body),
    ).toBeTruthy();
    cleanup();
    apiFetch.mockResolvedValue(json({ error: { code: "NOT_FOUND" } }, 404));
    await show(SigneringRoute);
    expect(await screen.findByText("404")).toBeTruthy();
  });

  it("offers a failed read again", async () => {
    apiFetch.mockResolvedValueOnce(json({ error: {} }, 500));
    apiFetch.mockResolvedValueOnce(answer(null));
    await show(SigneringRoute);
    expect(
      await screen.findByText(sv.signing_page.load_failed_body),
    ).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Försök igen" }));
    expect((await page()).variant).toBe("member");
  });
});

describe("/signera/$token", () => {
  beforeEach(() => {
    vi.spyOn(SigneraRoute, "useParams").mockReturnValue({
      token: "a/b",
    } as never);
  });

  it("is a public page, never indexed", async () => {
    const router = createRouter({ routeTree, history: createMemoryHistory() });
    for (const path of [
      "/signera/$token",
      "/verifiera",
      "/starta-bolag",
    ] as const)
      expect(router.routesByPath[path].parentRoute).toBe(RootRoute);
    const head = await (
      SigneraRoute.options.head as unknown as () => { meta: unknown[] }
    )();
    expect(head.meta).toEqual([
      { title: sv.signing_page.meta_title },
      { name: "robots", content: "noindex, nofollow" },
    ]);
  });

  it("hands the described request to the signing page", async () => {
    apiFetch.mockResolvedValue(json({ data: { request: { title: "Avtal" } } }));
    await show(SigneraRoute);
    expect(await page()).toEqual({
      name: "signing",
      basePath: "/signera/a%2Fb",
      initial: { request: { title: "Avtal" } },
      variant: "public",
    });
    expect(apiFetch.mock.calls[0][0]).toBe("/signera/a%2Fb");
  });

  it("tells a link that opens nothing from a read that failed", async () => {
    apiFetch.mockResolvedValue(json({ error: { code: "NOT_FOUND" } }, 404));
    await show(SigneraRoute);
    expect(
      await screen.findByRole("heading", { name: "Länken gäller inte längre" }),
    ).toBeTruthy();
    cleanup();
    apiFetch.mockResolvedValue(json({ error: {} }, 500));
    await show(SigneraRoute);
    expect(
      await screen.findByRole("heading", {
        name: "Signeringen kunde inte visas",
      }),
    ).toBeTruthy();
  });
});

describe("/starta-bolag", () => {
  const data = {
    formation: null,
    tic_enabled: true,
    shareholder_agreement: false,
    acceptance: { pending: ["terms"], analyticsConsent: null },
  };

  it("sends a signed-out visitor to the login and back", async () => {
    state.auth = { isLoading: false, isAuthenticated: false };
    await show(StartaBolagRoute);
    expect(redirect).toHaveBeenLastCalledWith("/login?next=/starta-bolag");
    expect(apiFetch).not.toHaveBeenCalled();
  });

  it("opens the interview, with the terms a new signup has not accepted", async () => {
    apiFetch.mockResolvedValue(json({ data }));
    await show(StartaBolagRoute);
    expect(await page()).toEqual({
      name: "formation",
      initial: null,
      ticEnabled: true,
      shareholderAgreement: false,
    });
    expect(redirect).toHaveBeenLastCalledWith(null);
    expect(screen.getByTestId("timeout")).toBeTruthy();
    expect(
      JSON.parse(screen.getByTestId("acceptance").textContent ?? ""),
    ).toEqual({
      state: data.acceptance,
      pathname: "/starta-bolag",
      company: null,
      role: null,
    });
    expect(document.title).toBe("Starta aktiebolag");
  });

  it("shows no terms when their state is unknown", async () => {
    apiFetch.mockResolvedValue(json({ data: { ...data, acceptance: null } }));
    await show(StartaBolagRoute);
    await page();
    expect(screen.queryByTestId("acceptance")).toBeNull();
  });
});

describe("/verifiera", () => {
  it("renders the check under its own title", async () => {
    await show(VerifieraRoute);
    expect((await page()).name).toBe("verify");
    expect(document.title).toBe(sv.verify_page.meta_title);
  });
});
