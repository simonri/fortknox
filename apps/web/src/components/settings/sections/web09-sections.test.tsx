// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  createMemoryHistory,
  createRootRoute,
  createRouter,
  RouterProvider,
} from "@tanstack/react-router";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
} from "@testing-library/react";
import type { ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  type CompanyContextValue,
  CompanyProvider,
} from "@/contexts/CompanyContext";
import sv from "@/messages/sv.json";
import {
  type AnpassaPackage,
  AnpassaSettingsContent,
} from "./AnpassaSettingsContent";
import {
  collectionsErrorMessageFor,
  providerWords,
} from "@/components/collections/collections-client";
import { CollectionsSettingsContent } from "./CollectionsSettingsContent";
import { DataSharingSettingsContent } from "./DataSharingSettingsContent";

/**
 * Fortknox-only cases (Accounted had no test for these tenancy.web.09 sections): each section's reads and writes
 * over the API, the owner/admin gates, and the retry and refresh paths that replace Next's router.refresh().
 */

const toastMock = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast: toastMock }),
  toast: toastMock,
}));
const refreshMock = vi.hoisted(() => vi.fn());
vi.mock("@/lib/navigation/app-router", () => ({
  useAppRouter: () => ({
    push: vi.fn(),
    replace: vi.fn(),
    refresh: refreshMock,
  }),
}));

const COMPANY: CompanyContextValue = {
  company: { id: "c1", name: "Acme AB", entity_type: "aktiebolag" },
  role: "owner",
  companies: [],
  isTeamMember: false,
  team: null,
  isSandbox: false,
  capabilities: [],
  assistantAvailable: true,
  trialEndsAt: null,
  entitlementState: "paid",
  trialExpiredAt: null,
};

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

interface Call {
  method: string;
  path: string;
  body: unknown;
}
const calls: Call[] = [];
let respond: (call: Call) => Response | undefined = () => undefined;
let queryClient: QueryClient;

beforeEach(() => {
  calls.length = 0;
  toastMock.mockReset();
  refreshMock.mockReset();
  respond = () => undefined;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const request = new Request(
        input instanceof Request ? input : String(input),
        init,
      );
      const text = await request.text();
      const call = {
        method: request.method,
        path: new URL(request.url).pathname,
        body: text ? JSON.parse(text) : undefined,
      };
      calls.push(call);
      return respond(call) ?? json({ data: null });
    }),
  );
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

async function renderAt(
  node: () => ReactNode,
  company: CompanyContextValue = COMPANY,
) {
  queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const router = createRouter({
    routeTree: createRootRoute({
      component: () => (
        <QueryClientProvider client={queryClient}>
          <IntlProvider locale="sv" messages={sv} onError={() => {}}>
            <CompanyProvider value={company}>{node()}</CompanyProvider>
          </IntlProvider>
        </QueryClientProvider>
      ),
    }),
    history: createMemoryHistory({ initialEntries: ["/settings"] }),
  });
  render(<RouterProvider router={router} />);
  await act(() => router.load());
  await settle();
}

async function settle() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
}

const writes = () =>
  calls
    .filter((c) => c.method !== "GET")
    .map((c) => ({ method: c.method, path: c.path, body: c.body }));

describe("DataSharingSettingsContent", () => {
  const t = sv.settings_data_sharing;

  it("saves a switch with PATCH /settings/data-sharing and takes the answer's choices", async () => {
    respond = (call) =>
      call.method === "PATCH"
        ? json({ data: { ai: true, pooling: false, contribution: false } })
        : undefined;
    await renderAt(() => (
      <DataSharingSettingsContent
        initialChoices={{ ai: true, pooling: true, contribution: false }}
      />
    ));
    expect(screen.getByRole("heading", { name: t.title })).toBeTruthy();
    const pooling = screen.getByRole("switch", { name: t.pooling_label });
    expect(pooling.getAttribute("aria-checked")).toBe("true");
    fireEvent.click(pooling);
    await settle();
    expect(writes()).toEqual([
      {
        method: "PATCH",
        path: "/settings/data-sharing",
        body: { pooling: false },
      },
    ]);
    expect(pooling.getAttribute("aria-checked")).toBe("false");
    expect(toastMock).toHaveBeenCalledWith({ title: t.pooling_off_toast });
    // Only the AI switch changes what the menu shows.
    expect(refreshMock).not.toHaveBeenCalled();
  });

  it("refreshes the shell after the AI switch moves", async () => {
    respond = (call) =>
      call.method === "PATCH"
        ? json({ data: { ai: false, pooling: true, contribution: false } })
        : undefined;
    await renderAt(() => (
      <DataSharingSettingsContent
        initialChoices={{ ai: true, pooling: true, contribution: false }}
      />
    ));
    fireEvent.click(screen.getByRole("switch", { name: t.ai_label }));
    await settle();
    expect(refreshMock).toHaveBeenCalledTimes(1);
    expect(toastMock).toHaveBeenCalledWith({ title: t.ai_off_toast });
  });

  it("toasts the server's sentence and keeps the state when the save is refused", async () => {
    respond = (call) =>
      call.method === "PATCH"
        ? json(
            {
              error: {
                code: "FORBIDDEN",
                message: "Nej",
                message_en: "No",
              },
            },
            403,
          )
        : undefined;
    await renderAt(() => (
      <DataSharingSettingsContent
        initialChoices={{ ai: true, pooling: true, contribution: false }}
      />
    ));
    const contribution = screen.getByRole("switch", {
      name: t.contribution_label,
    });
    fireEvent.click(contribution);
    await settle();
    expect(contribution.getAttribute("aria-checked")).toBe("false");
    expect(toastMock).toHaveBeenCalledWith(
      expect.objectContaining({ title: t.save_failed, variant: "destructive" }),
    );
  });

  it("shows the switches read-only to a member", async () => {
    await renderAt(
      () => (
        <DataSharingSettingsContent
          initialChoices={{ ai: true, pooling: true, contribution: false }}
        />
      ),
      { ...COMPANY, role: "member" },
    );
    for (const name of [t.ai_label, t.pooling_label, t.contribution_label])
      expect(
        (screen.getByRole("switch", { name }) as HTMLButtonElement).disabled,
      ).toBe(true);
  });

  it("offers a retry when the choices could not be read, which refetches the page's query", async () => {
    await renderAt(() => <DataSharingSettingsContent initialChoices={null} />);
    const invalidate = vi.spyOn(queryClient, "invalidateQueries");
    fireEvent.click(screen.getByRole("button", { name: sv.common.retry }));
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: ["settings", "data-sharing"],
    });
    expect(refreshMock).toHaveBeenCalledTimes(1);
  });
});

describe("AnpassaSettingsContent", () => {
  const t = sv.settings_anpassa;
  const PACKAGES: AnpassaPackage[] = [
    {
      id: "bookkeeping",
      switchable: false,
      availability: "on",
      switchedOff: false,
      openObligations: [],
      switchOnBlocked: null,
    },
    {
      id: "payroll",
      switchable: true,
      availability: "on",
      switchedOff: false,
      openObligations: [],
      switchOnBlocked: null,
    },
    {
      id: "assets",
      switchable: true,
      availability: "off",
      switchedOff: true,
      openObligations: [],
      switchOnBlocked: null,
    },
  ];
  const name = (id: keyof typeof t.packages) => t.packages[id].name;
  const fill = (text: string, values: Record<string, string>) =>
    text.replace(/\{(\w+)\}/g, (_, k: string) => values[k] ?? "");

  const renderPage = (packages: AnpassaPackage[] | null = PACKAGES) =>
    renderAt(() => (
      <AnpassaSettingsContent
        profileNameSv="Aktiebolag"
        profileName="Limited company"
        packages={packages}
      />
    ));

  it("stages a switch-on with POST /packages/:id, commits it and refreshes", async () => {
    respond = (call) => {
      if (call.path === "/packages/assets")
        return json({ data: { pending_operation_id: "op-1" } });
      if (call.path === "/pending-operations/op-1/commit")
        return json({ data: {} });
      return undefined;
    };
    await renderPage();
    expect(
      (screen.getByLabelText(t.profile_label) as HTMLInputElement).value,
    ).toBe("Aktiebolag");
    fireEvent.click(
      screen.getByRole("switch", {
        name: fill(t.switch_aria, { name: name("assets") }),
      }),
    );
    await settle();
    expect(writes()).toEqual([
      { method: "POST", path: "/packages/assets", body: { enabled: true } },
      {
        method: "POST",
        path: "/pending-operations/op-1/commit",
        body: undefined,
      },
    ]);
    expect(toastMock).toHaveBeenCalledWith({
      title: fill(t.switched_on, { name: name("assets") }),
    });
    expect(refreshMock).toHaveBeenCalledTimes(1);
  });

  it("asks before switching off, listing what the dry run says is still open", async () => {
    respond = (call) => {
      if (
        call.path === "/packages/payroll" &&
        (call.body as { dry_run?: boolean }).dry_run
      )
        return json({
          data: { open_obligations: ["unpaid_customer_invoices"] },
        });
      if (call.path === "/packages/payroll")
        return json({ data: { pending_operation_id: "op-2" } });
      if (call.path === "/pending-operations/op-2/commit")
        return json({ data: { winding_down: true } });
      return undefined;
    };
    await renderPage();
    fireEvent.click(
      screen.getByRole("switch", {
        name: fill(t.switch_aria, { name: name("payroll") }),
      }),
    );
    await settle();
    expect(writes()).toEqual([
      {
        method: "POST",
        path: "/packages/payroll",
        body: { enabled: false, dry_run: true },
      },
    ]);
    expect(
      screen.getByText(t.obligations.unpaid_customer_invoices),
    ).toBeTruthy();
    fireEvent.click(
      screen.getByRole("button", {
        name: fill(t.off_dialog_confirm, { name: name("payroll") }),
      }),
    );
    await settle();
    expect(writes().slice(1)).toEqual([
      { method: "POST", path: "/packages/payroll", body: { enabled: false } },
      {
        method: "POST",
        path: "/pending-operations/op-2/commit",
        body: undefined,
      },
    ]);
    expect(toastMock).toHaveBeenCalledWith(
      expect.objectContaining({
        title: fill(t.winding_down_toast, { name: name("payroll") }),
      }),
    );
  });

  it("adds the waiting-for-an-admin line when the commit is refused with 403", async () => {
    respond = (call) => {
      if (call.path === "/packages/assets")
        return json({ data: { pending_operation_id: "op-3" } });
      if (call.path === "/pending-operations/op-3/commit")
        return json(
          { error: { code: "FORBIDDEN", message: "Nej.", message_en: "No." } },
          403,
        );
      return undefined;
    };
    await renderPage();
    fireEvent.click(
      screen.getByRole("switch", {
        name: fill(t.switch_aria, { name: name("assets") }),
      }),
    );
    await settle();
    const toast = toastMock.mock.calls[0]?.[0] as {
      title: string;
      description: string;
    };
    expect(toast.title).toBe(fill(t.switch_failed, { name: name("assets") }));
    expect(toast.description.endsWith(t.waiting_for_admin)).toBe(true);
    expect(refreshMock).not.toHaveBeenCalled();
  });

  it("keeps the always-on package locked and every switch read-only for a member", async () => {
    await renderAt(
      () => (
        <AnpassaSettingsContent
          profileNameSv="Aktiebolag"
          profileName="Limited company"
          packages={PACKAGES}
        />
      ),
      { ...COMPANY, role: "member" },
    );
    expect(
      (screen.getByRole("switch", { name: t.always_on }) as HTMLButtonElement)
        .disabled,
    ).toBe(true);
    expect(
      (
        screen.getByRole("switch", {
          name: fill(t.switch_aria, { name: name("payroll") }),
        }) as HTMLButtonElement
      ).disabled,
    ).toBe(true);
  });

  it("retries a failed read by refetching the page's query", async () => {
    await renderPage(null);
    const invalidate = vi.spyOn(queryClient, "invalidateQueries");
    fireEvent.click(screen.getByRole("button", { name: sv.common.retry }));
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: ["settings", "anpassa"],
    });
  });
});

describe("CollectionsSettingsContent", () => {
  const t = sv.settings_collections;
  const settings = (over: Record<string, unknown> = {}) => ({
    availability: {
      obligations: false,
      sandbox: false,
      start: "activate",
      connection: null,
      displayName: "Inkasso AB",
    },
    connection: null,
    provider: {
      profile: { termsVersion: "v1", feeSummarySv: "100 kr per ärende" },
      features: { stepApprovalAction: true },
    },
    activation: {},
    canManage: true,
    ...over,
  });
  const answer = (data: unknown) => (call: Call) =>
    call.path === "/settings/collections" ? json({ data }) : undefined;

  it("offers the activation to an owner when the provider is offered, with its fees", async () => {
    respond = answer(settings());
    await renderAt(() => <CollectionsSettingsContent />);
    expect(screen.getByRole("heading", { name: t.title })).toBeTruthy();
    expect(screen.getByText(t.status_not_started)).toBeTruthy();
    expect(screen.getByText("100 kr per ärende")).toBeTruthy();
    expect(screen.getByRole("button", { name: t.activate })).toBeTruthy();
    expect(calls.map((c) => c.path)).toContain("/settings/collections");
  });

  it("says only an owner or admin activates, to a member", async () => {
    respond = answer(settings({ canManage: false }));
    await renderAt(() => <CollectionsSettingsContent />);
    expect(screen.getByText(t.admin_only)).toBeTruthy();
    expect(screen.queryByRole("button", { name: t.activate })).toBeNull();
  });

  it("says collections is not offered when the provider lacks the approval step", async () => {
    respond = answer(
      settings({
        provider: {
          profile: { termsVersion: "v1" },
          features: { stepApprovalAction: false },
        },
      }),
    );
    await renderAt(() => <CollectionsSettingsContent />);
    expect(screen.getByText(t.unavailable_not_offered, { exact: false }))
      .toBeTruthy();
  });

  it("says collections is not switched on while the installation keeps it hidden", async () => {
    respond = answer(
      settings({
        availability: {
          obligations: false,
          start: "hidden",
          connection: null,
          displayName: null,
        },
      }),
    );
    await renderAt(() => <CollectionsSettingsContent />);
    expect(screen.getByText(t.unavailable, { exact: false })).toBeTruthy();
  });

  it("shows a degraded connection's cause, lower-cased after the provider's name", async () => {
    respond = answer(
      settings({
        connection: {
          id: "k1",
          displayName: "Inkasso AB",
          state: "active",
          subStatus: null,
          health: "degraded",
          healthCause: "COLLECTIONS_DISABLED",
          healthAction: null,
          submittedAt: "2026-11-01",
          onboarded: true,
        },
      }),
    );
    await renderAt(() => <CollectionsSettingsContent />);
    expect(
      screen.getByText(
        "Kopplingen till Inkasso AB har problem: inkasso är inte tillgängligt just nu.",
      ),
    ).toBeTruthy();
  });

  it("offers a retry when the settings could not be read, and reads again", async () => {
    respond = (call) =>
      call.path === "/settings/collections"
        ? json({ error: { code: "X", message: "x" } }, 500)
        : undefined;
    await renderAt(() => <CollectionsSettingsContent />);
    respond = answer(settings());
    fireEvent.click(screen.getByRole("button", { name: sv.common.retry }));
    await settle();
    expect(
      calls.filter((c) => c.path === "/settings/collections"),
    ).toHaveLength(2);
    expect(screen.getByRole("button", { name: t.activate })).toBeTruthy();
  });

  it("names the provider with its Swedish possessive and the neutral word as fallback", () => {
    expect(providerWords("Inkasso AB", "sv")).toEqual({
      provider: "Inkasso AB",
      providerOwner: "Inkasso ABs",
    });
    expect(providerWords("Kredix", "sv").providerOwner).toBe("Kredix");
    expect(providerWords(null, "en")).toEqual({
      provider: "the collection agency",
      providerOwner: "the collection agency's",
    });
    expect(collectionsErrorMessageFor(null, "Inkasso AB")).toBe("");
    expect(
      collectionsErrorMessageFor("SOMETHING_UNKNOWN", "Inkasso AB").length,
    ).toBeGreaterThan(0);
  });
});
