// @vitest-environment jsdom
import { useToast } from "@fortknox/ui/hooks/use-toast";
import {
  focusManager,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import {
  createMemoryHistory,
  createRootRoute,
  createRoute,
  createRouter,
  Outlet,
  RouterProvider,
} from "@tanstack/react-router";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import type { ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MigrationResults } from "@/extensions/general/arcim-migration/types";
import { apiFetch } from "@/lib/extensions/api-fetch";
import type { ProviderMigrationStatus } from "@/lib/providers/migration-contract";
import sv from "@/messages/sv.json";
import { makeQueryClient } from "@/providers/react-query";

// The migration wizard (ArcimMigrationWorkspace) and the two pieces it mounts (InvoiceCompletionRecovery,
// ProviderMigrationProgress), ported early from web.03 and web.05. Accounted had no tests of these components.
// The owners' stubs it reads (tenancy's getBranding, ledger's useAccounts, import_export's migrate plan) are mocked
// with the behavior the TS had.

vi.mock("@/lib/branding/service", () => ({
  getBranding: () => ({ appName: "Fortknox" }),
}));
vi.mock("@/lib/reference-data/hooks", () => ({
  useAccounts: () => ({
    accounts: [],
    isLoading: false,
    error: null,
    refresh: async () => [],
  }),
}));
vi.mock("@/contexts/CompanyContext", () => ({
  useCompany: () => ({ company: { id: "co-1", name: "AB" }, role: "owner" }),
}));
const track = vi.hoisted(() => ({ clicked: vi.fn(), finished: vi.fn() }));
vi.mock("./arcim-connect-track", () => ({
  trackMigrationConnectClicked: track.clicked,
  trackMigrationConnectFinished: track.finished,
}));
// migrate-plan.ts as the TS wrote it (import_export.api.03 ports it): one request per selected step, results folded.
vi.mock("@/extensions/general/arcim-migration/lib/migrate-plan", () => ({
  buildMigrateRequests: (
    consentId: string,
    selected: Record<string, boolean>,
  ) =>
    ["importCompanyInfo", "importAssets"]
      .filter((step) => selected[step] === true)
      .map((step, index, steps) => ({
        step,
        label: "Hämtar företagsinformation...",
        body: {
          consentId,
          importCompanyInfo: step === "importCompanyInfo",
          importAssets: step === "importAssets",
          reconcileVouchers: index === steps.length - 1,
          suggestParties: index === steps.length - 1,
        },
      })),
  mergeMigrationResults: (
    into: MigrationResults,
    next: MigrationResults | null | undefined,
  ) => (next ? { ...into, ...next } : into),
}));

const { default: ArcimMigrationWorkspace } = await import(
  "./ArcimMigrationWorkspace"
);
const { default: InvoiceCompletionRecovery } = await import(
  "./InvoiceCompletionRecovery"
);
const { default: ProviderMigrationProgress } = await import(
  "./ProviderMigrationProgress"
);

const API_ORIGIN = "http://127.0.0.1:8100";
const BASE = "/extensions/ext/arcim-migration";

type Handler = (request: Request) => Response | Promise<Response>;

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

function emptyStatus(overrides: Record<string, unknown> = {}) {
  return {
    consents: [],
    sieImports: [],
    hasCompletedSieImport: false,
    latestCompletedSieImport: null,
    unfinishedConnect: null,
    entityCounts: { customers: 0, suppliers: 0, invoices: 0 },
    ...overrides,
  };
}

/** Routes the generated client's Request by `METHOD path`; anything unrouted answers 404. */
function stubApi(routes: Record<string, Handler>) {
  const calls: { method: string; path: string; body: string }[] = [];
  const fetchMock = vi.fn(async (request: Request) => {
    const url = new URL(request.url);
    const body = request.method === "GET" ? "" : await request.clone().text();
    calls.push({
      method: request.method,
      path: url.pathname + url.search,
      body,
    });
    const handler =
      routes[`${request.method} ${url.pathname}${url.search}`] ??
      routes[`${request.method} ${url.pathname}`];
    return handler ? handler(request) : json({ error: "not found" }, 404);
  });
  vi.stubGlobal("fetch", fetchMock);
  return calls;
}

function baseRoutes(
  overrides: Record<string, Handler> = {},
): Record<string, Handler> {
  return {
    [`GET ${BASE}/status`]: () => json(emptyStatus()),
    [`GET ${BASE}/migration-jobs`]: () => json({ data: null }),
    [`GET ${BASE}/invoice-completion`]: () => json({ data: null }),
    ...overrides,
  };
}

function Toasts() {
  const { toasts } = useToast();
  return (
    <ul>
      {toasts.map((t) => (
        <li key={t.id}>
          {t.title}
          {t.description ? `: ${t.description}` : ""}
        </li>
      ))}
    </ul>
  );
}

async function renderInApp(
  ui: () => ReactNode,
  queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  }),
) {
  const root = createRootRoute({ component: Outlet });
  const router = createRouter({
    routeTree: root.addChildren([
      createRoute({
        getParentRoute: () => root,
        path: "/e/general/arcim-migration",
        component: () => (
          <>
            {/* First, so its listener is subscribed before the wizard's mount effects toast. */}
            <Toasts />
            {ui()}
          </>
        ),
      }),
    ]),
    history: createMemoryHistory({
      initialEntries: ["/e/general/arcim-migration"],
    }),
  });
  render(
    <QueryClientProvider client={queryClient}>
      <IntlProvider locale="sv" messages={sv} onError={() => {}}>
        <RouterProvider router={router} />
      </IntlProvider>
    </QueryClientProvider>,
  );
  await act(() => router.load());
  return router;
}

const wizard = () => <ArcimMigrationWorkspace userId="u-1" />;

function ndjson(chunks: string[]): Response {
  const encoder = new TextEncoder();
  const body = new ReadableStream<Uint8Array>({
    start(controller) {
      for (const chunk of chunks) controller.enqueue(encoder.encode(chunk));
      controller.close();
    },
  });
  return new Response(body, {
    status: 200,
    headers: { "content-type": "application/x-ndjson" },
  });
}

beforeEach(() => {
  window.history.replaceState({}, "", "/e/general/arcim-migration");
  window.sessionStorage.clear();
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe("ArcimMigrationWorkspace provider step", () => {
  it("asks for an SIE file first and gates Visma and Bokio until one is imported", async () => {
    const calls = stubApi(baseRoutes());
    await renderInApp(wizard);

    expect(
      await screen.findByText("Välj ditt nuvarande bokföringssystem"),
    ).toBeTruthy();
    expect(
      await screen.findByText(/Bokio och Visma hämtar endast kunder/),
    ).toBeTruthy();
    const visma = screen.getByText("Visma").closest("button")!;
    const fortnox = screen.getByText("Fortnox").closest("button")!;
    expect(visma.disabled).toBe(true);
    expect(fortnox.disabled).toBe(false);
    expect(screen.getAllByText("SIE krävs först")).toHaveLength(2);
    expect(calls.map((c) => `${c.method} ${c.path}`)).toEqual(
      expect.arrayContaining([
        `GET ${BASE}/status`,
        `GET ${BASE}/migration-jobs`,
        `GET ${BASE}/invoice-completion`,
      ]),
    );
  });

  it("lists an active connection and disconnects it with a toast", async () => {
    let disconnected = false;
    const calls = stubApi(
      baseRoutes({
        [`GET ${BASE}/status`]: () =>
          json(
            emptyStatus(
              disconnected
                ? {}
                : {
                    consents: [
                      {
                        id: "consent-1",
                        provider: "fortnox",
                        status: 1,
                        companyName: "Exempel AB",
                        createdAt: "2026-03-01T10:00:00Z",
                      },
                    ],
                    hasCompletedSieImport: true,
                  },
            ),
          ),
        [`DELETE ${BASE}/disconnect`]: () => {
          disconnected = true;
          return json({ ok: true });
        },
      }),
    );
    await renderInApp(wizard);

    expect(await screen.findByText("Anslut ytterligare system")).toBeTruthy();
    expect(screen.getByText("Kör migreringen igen")).toBeTruthy();
    expect(screen.getByText(/Exempel AB/)).toBeTruthy();

    fireEvent.click(screen.getByLabelText("Koppla från Fortnox"));

    expect(
      await screen.findByText("Frånkopplad: Anslutningen har tagits bort."),
    ).toBeTruthy();
    const del = calls.find((c) => c.method === "DELETE")!;
    expect(del.path).toBe(`${BASE}/disconnect`);
    expect(JSON.parse(del.body)).toEqual({ consentId: "consent-1" });
    expect(
      await screen.findByText("Välj ditt nuvarande bokföringssystem"),
    ).toBeTruthy();
  });

  it("shows the server's message verbatim when the disconnect is refused", async () => {
    stubApi(
      baseRoutes({
        [`GET ${BASE}/status`]: () =>
          json(
            emptyStatus({
              consents: [{ id: "consent-1", provider: "fortnox", status: 1 }],
            }),
          ),
        [`DELETE ${BASE}/disconnect`]: () =>
          json({ error: { code: "X", message: "Det gick inte." } }, 400),
      }),
    );
    await renderInApp(wizard);

    fireEvent.click(await screen.findByLabelText("Koppla från Fortnox"));

    expect(await screen.findByText("Det gick inte.")).toBeTruthy();
  });
});

describe("ArcimMigrationWorkspace connect step", () => {
  it("submits a Bokio token, then loads the preview", async () => {
    const calls = stubApi(
      baseRoutes({
        [`GET ${BASE}/status`]: () =>
          json(emptyStatus({ hasCompletedSieImport: true })),
        [`POST ${BASE}/connect`]: () =>
          json({ consentId: "consent-9", authType: "token" }),
        [`POST ${BASE}/submit-token`]: () => json({ ok: true }),
        [`GET ${BASE}/preview`]: () =>
          json({
            consent: { id: "consent-9", provider: "bokio", status: 1 },
            companyInfo: null,
            sieAvailable: false,
            sieStats: null,
            assetStats: null,
            hasSieData: true,
          }),
      }),
    );
    await renderInApp(wizard);

    fireEvent.click(
      (await screen.findByText("Bokio")).closest("button") as HTMLElement,
    );
    expect(await screen.findByText("Anslut till Bokio")).toBeTruthy();
    fireEvent.change(await screen.findByLabelText(/API-nyckel|token/i), {
      target: { value: "secret-token" },
    });
    fireEvent.change(screen.getByLabelText(/ID/), {
      target: { value: "14ccad83" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Anslut" }));

    expect(await screen.findByText("Anslutet till Bokio")).toBeTruthy();
    expect(
      screen.getByText(/Bokföringsdatan är redan importerad via SIE-fil/),
    ).toBeTruthy();
    const submit = calls.find((c) => c.path === `${BASE}/submit-token`)!;
    expect(JSON.parse(submit.body)).toEqual({
      consentId: "consent-9",
      provider: "bokio",
      apiToken: "secret-token",
      companyId: "14ccad83",
    });
    expect(
      calls.some((c) => c.path === `${BASE}/preview?consentId=consent-9`),
    ).toBe(true);
    expect(track.clicked).toHaveBeenCalledWith("bokio");
    expect(track.finished).toHaveBeenCalledWith("bokio", "success");
  });

  it("reports an OAuth error return in the connect step and as a toast", async () => {
    window.history.replaceState(
      {},
      "",
      "/e/general/arcim-migration?migration=error&provider=fortnox&reason=Fortnox%20nekade%20anslutningen.",
    );
    stubApi(baseRoutes());
    await renderInApp(wizard);

    expect(await screen.findByText("Anslut till Fortnox")).toBeTruthy();
    expect(
      await screen.findByText("Fortnox nekade anslutningen."),
    ).toBeTruthy();
    expect(
      screen.getByText("Anslutning misslyckades: Fortnox nekade anslutningen."),
    ).toBeTruthy();
    expect(window.location.search).toBe("");
  });

  it("takes the OAuth popup's message from the API origin and ignores any other origin or window", async () => {
    const calls = stubApi(
      baseRoutes({
        [`POST ${BASE}/connect`]: () =>
          json({
            consentId: "consent-5",
            authType: "oauth",
            authUrl: "https://apps.fortnox.example/oauth",
          }),
        [`GET ${BASE}/preview`]: () =>
          json({
            consent: { id: "consent-5", provider: "fortnox", status: 1 },
            companyInfo: null,
            sieAvailable: false,
            sieStats: null,
            assetStats: null,
            hasSieData: true,
          }),
      }),
    );
    const popup = { closed: false, close: vi.fn() } as unknown as Window;
    vi.spyOn(window, "open").mockReturnValue(popup);
    await renderInApp(wizard);
    fireEvent.click(
      (await screen.findByText("Fortnox")).closest("button") as HTMLElement,
    );
    fireEvent.click(
      await screen.findByRole("button", { name: "Logga in i Fortnox" }),
    );

    // The callback page posts from the window the wizard opened; a message is
    // taken only from that window and from the API's or this page's origin.
    const post = async (origin: string, source: Window | null) => {
      const event = new MessageEvent("message", {
        origin,
        data: { type: "arcim-oauth-success", consentId: "consent-5" },
      });
      Object.defineProperty(event, "source", { value: source });
      // The preview request goes out after the client resolves its token: let it.
      await act(async () => {
        window.dispatchEvent(event);
        await new Promise((resolve) => setTimeout(resolve, 50));
      });
    };
    const previewed = () =>
      calls.some((c) => c.path.startsWith(`${BASE}/preview`));

    await post("https://evil.example", popup);
    expect(previewed()).toBe(false);
    await post(API_ORIGIN, null);
    expect(previewed()).toBe(false);

    await post(API_ORIGIN, popup);
    expect(await screen.findByText("Anslutet till Fortnox")).toBeTruthy();
    expect(
      calls.some((c) => c.path === `${BASE}/preview?consentId=consent-5`),
    ).toBe(true);
  });
});

/** Connect an existing Fortnox consent, skip SIE (already imported), keep only company info, start. */
async function runCompanyInfoMigration(migrate: Handler) {
  const calls = stubApi(
    baseRoutes({
      [`GET ${BASE}/status`]: () =>
        json(emptyStatus({ hasCompletedSieImport: true })),
      [`POST ${BASE}/connect`]: () =>
        json({
          consentId: "consent-7",
          authType: "oauth",
          alreadyConnected: true,
        }),
      [`GET ${BASE}/preview`]: () =>
        json({
          consent: { id: "consent-7", provider: "fortnox", status: 1 },
          companyInfo: null,
          sieAvailable: false,
          sieStats: null,
          assetStats: null,
          hasSieData: true,
        }),
      [`POST ${BASE}/migrate`]: migrate,
      [`POST ${BASE}/accept`]: () => json({ ok: true }),
    }),
  );
  await renderInApp(wizard);
  fireEvent.click(
    (await screen.findByText("Fortnox")).closest("button") as HTMLElement,
  );
  fireEvent.click(await screen.findByRole("button", { name: /Fortsätt/ }));
  await screen.findByText("Vad vill du importera?");
  for (const label of [
    "Kunder",
    "Leverantörer",
    "Kundfakturor",
    "Leverantörsfakturor",
    "Anläggningstillgångar",
  ]) {
    fireEvent.click(screen.getByText(label));
  }
  fireEvent.click(screen.getByRole("button", { name: /Starta migrering/ }));
  const confirm = await screen.findAllByRole("button", {
    name: /Starta migrering/,
  });
  fireEvent.click(confirm[confirm.length - 1]!);
  return calls;
}

describe("ArcimMigrationWorkspace migration run", () => {
  it("reads the /migrate NDJSON stream, skipping a torn line, and shows the result", async () => {
    const calls = await runCompanyInfoMigration(() =>
      ndjson([
        '{"kind":"progress","currentStep":"Hämtar","progress":20}\n{"kind":"pro',
        "gress-torn\n",
        '{"kind":"done","results":{"companyInfo":{"imported":true}}}\n',
      ]),
    );

    // Company info is re-fetched on every run, so on its own it is not new data (the TS's verdict).
    expect(await screen.findByText("Allt är redan uppdaterat.")).toBeTruthy();
    expect(screen.getByText("Företagsinformation")).toBeTruthy();
    expect(screen.getByText("Importerad")).toBeTruthy();
    expect(
      screen.getByText("Migrering klar: Din bokföringsdata har importerats."),
    ).toBeTruthy();
    const migrate = calls.find((c) => c.path === `${BASE}/migrate`)!;
    expect(JSON.parse(migrate.body)).toEqual({
      consentId: "consent-7",
      importCompanyInfo: true,
      importAssets: false,
      reconcileVouchers: false,
      suggestParties: false,
    });
    expect(calls.some((c) => c.path === `${BASE}/accept`)).toBe(true);
    expect(
      calls.some(
        (c) => c.path === `${BASE}/migration-jobs` && c.method === "POST",
      ),
    ).toBe(false);
  });

  it("refuses a stream that ends without its terminal line", async () => {
    await runCompanyInfoMigration(() =>
      ndjson(['{"kind":"progress","currentStep":"Hämtar","progress":20}\n']),
    );

    expect(await screen.findByText("Migreringen misslyckades")).toBeTruthy();
    expect(
      screen.getByText(
        "Anslutningen bröts innan migreringen bekräftades. Ladda om sidan och kontrollera om kunder och fakturor redan har importerats innan du försöker igen.",
      ),
    ).toBeTruthy();
  });

  it("shows a streamed error envelope verbatim", async () => {
    await runCompanyInfoMigration(() =>
      ndjson([
        '{"kind":"error","error":{"code":"PROVIDER_LICENSE_MISSING","message":"Fortnox-licensen saknas."}}\n',
      ]),
    );

    expect(await screen.findByText("Fortnox-licensen saknas.")).toBeTruthy();
  });
});

function jobStatus(
  state: ProviderMigrationStatus["job"]["state"],
  errorCode: string | null = null,
): ProviderMigrationStatus {
  return {
    job: {
      id: "job-1",
      company_id: "co-1",
      user_id: "u-1",
      consent_id: "consent-1",
      provider: "fortnox",
      account_key: "k",
      resources: ["customers"],
      resource_index: 0,
      next_page: 0,
      phase: state === "completed" ? "completed" : "import",
      state,
      attempt: 1,
      worker_id: null,
      lease_until: null,
      next_attempt_at: null,
      failures: 0,
      error_code: errorCode,
      fiscal_year_scope: null,
      created_at: "2026-11-01T00:00:00Z",
      updated_at: "2026-11-01T00:00:00Z",
    },
    counts: [
      {
        resource: "customers",
        total: 10,
        imported: 4,
        completed: 4,
        skipped: 0,
        needs_attention: 1,
        pending: 5,
        fx_unresolved: 0,
        vat_unresolved: 0,
        credit_notes_unlinked: 0,
      },
    ],
    issues: [],
    review: {
      total: 0,
      acceptable: false,
      unchanged: false,
      truncated: false,
      staleOutsideYears: 0,
    },
  };
}

describe("ProviderMigrationProgress", () => {
  it("polls the job, shows its counts and hands a completed job to onResult", {
    timeout: 15_000,
  }, async () => {
    let state: ProviderMigrationStatus["job"]["state"] = "running";
    const calls = stubApi({
      [`GET ${BASE}/migration-jobs?jobId=job-1`]: () =>
        json({ data: jobStatus(state) }),
      [`POST ${BASE}/migration-jobs/run`]: () => json({ ok: true }),
    });
    const onResult = vi.fn();
    await renderInApp(() => (
      <ProviderMigrationProgress
        jobId="job-1"
        onResult={onResult}
        onReconnect={() => {}}
      />
    ));

    expect(await screen.findByText("Importen pågår")).toBeTruthy();
    expect(
      await screen.findByText(
        "4 av 10 importerade, 5 kvar, 1 behöver ses över",
      ),
    ).toBeTruthy();
    await waitFor(() =>
      expect(calls.some((c) => c.path === `${BASE}/migration-jobs/run`)).toBe(
        true,
      ),
    );
    state = "completed";
    await waitFor(() => expect(onResult).toHaveBeenCalledTimes(1), {
      timeout: 10_000,
    });
    expect(onResult.mock.calls[0]![0].job.state).toBe("completed");
  });

  it("offers reconnect for an expired connection", async () => {
    stubApi({
      [`GET ${BASE}/migration-jobs?jobId=job-1`]: () =>
        json({ data: jobStatus("needs_attention", "PROVIDER_AUTH_EXPIRED") }),
    });
    const onReconnect = vi.fn();
    await renderInApp(() => (
      <ProviderMigrationProgress
        jobId="job-1"
        onResult={() => {}}
        onReconnect={onReconnect}
      />
    ));

    fireEvent.click(await screen.findByRole("button", { name: "Återanslut" }));
    expect(onReconnect).toHaveBeenCalledTimes(1);
  });
});

describe("InvoiceCompletionRecovery", () => {
  it("renders nothing without a blocked completion", async () => {
    let answered = false;
    stubApi({
      [`GET ${BASE}/invoice-completion`]: () => {
        answered = true;
        return json({ data: null });
      },
    });
    await renderInApp(() => (
      <div data-testid="host">
        <InvoiceCompletionRecovery onReconnect={() => {}} />
      </div>
    ));
    await waitFor(() => expect(answered).toBe(true));
    await act(async () => {});
    expect(screen.getByTestId("host").textContent).toBe("");
  });

  it("asks for a reconnect when the connection expired", async () => {
    stubApi({
      [`GET ${BASE}/invoice-completion`]: () =>
        json({
          data: {
            consentId: "consent-1",
            blockId: "b-1",
            reason: "PROVIDER_AUTH_EXPIRED",
          },
        }),
    });
    const onReconnect = vi.fn();
    await renderInApp(() => (
      <InvoiceCompletionRecovery onReconnect={onReconnect} />
    ));

    expect(
      await screen.findByText(/väntar på att du återansluter Fortnox/),
    ).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Återanslut" }));
    expect(onReconnect).toHaveBeenCalledWith("consent-1");
  });

  it("retries a licence block and says the lines are queued", async () => {
    let blocked = true;
    const calls = stubApi({
      [`GET ${BASE}/invoice-completion`]: () =>
        json({
          data: blocked
            ? {
                consentId: "consent-1",
                blockId: "b-1",
                reason: "PROVIDER_LICENSE_MISSING",
              }
            : null,
        }),
      [`POST ${BASE}/invoice-completion/retry`]: () => {
        blocked = false;
        return json({ data: { queued: true } });
      },
    });
    await renderInApp(() => (
      <InvoiceCompletionRecovery onReconnect={() => {}} />
    ));

    fireEvent.click(
      await screen.findByRole("button", { name: "Försök hämta igen" }),
    );

    expect(
      await screen.findByText(
        /Fakturaraderna hämtas vid nästa automatiska körning/,
      ),
    ).toBeTruthy();
    const retry = calls.find((c) => c.method === "POST")!;
    expect(JSON.parse(retry.body)).toEqual({
      consentId: "consent-1",
      blockId: "b-1",
    });
  });
});

describe("InvoiceCompletionRecovery status read (app QueryClient)", () => {
  it("shows the connection notice on the first failed read, while retries still run", async () => {
    let reads = 0;
    stubApi({
      [`GET ${BASE}/invoice-completion`]: () => {
        reads += 1;
        return json({ error: { message: "down" } }, 500);
      },
    });
    // The app's own client: shouldRetryQuery retries the status-less Error readStatus throws, so `error`
    // stays null until the retries run out; SWR set it on the first failure.
    await renderInApp(
      () => <InvoiceCompletionRecovery onReconnect={() => {}} />,
      makeQueryClient(),
    );

    expect(
      await screen.findByText(/Statusen kan inte hämtas just nu/),
    ).toBeTruthy();
    expect(reads).toBe(1);
  });

  it("reads again on window focus and on a remount, as SWR revalidated", async () => {
    let reads = 0;
    stubApi({
      [`GET ${BASE}/invoice-completion`]: () => {
        reads += 1;
        return json({ data: null });
      },
    });
    const queryClient = makeQueryClient();
    await renderInApp(
      () => <InvoiceCompletionRecovery onReconnect={() => {}} />,
      queryClient,
    );
    await waitFor(() => expect(reads).toBe(1));

    act(() => {
      focusManager.setFocused(false);
      focusManager.setFocused(true);
    });
    await waitFor(() => expect(reads).toBe(2));
    focusManager.setFocused(undefined);

    cleanup();
    await renderInApp(
      () => <InvoiceCompletionRecovery onReconnect={() => {}} />,
      queryClient,
    );
    await waitFor(() => expect(reads).toBe(3));
  });
});

describe("apiFetch signal", () => {
  it("passes the abort signal through to fetch", async () => {
    let seen: AbortSignal | undefined;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (request: Request) => {
        seen = request.signal;
        return json({ ok: true });
      }),
    );
    const controller = new AbortController();
    await apiFetch(`${BASE}/status`, { signal: controller.signal });
    expect(seen?.aborted).toBe(false);
    controller.abort();
    expect(seen?.aborted).toBe(true);
  });
});
