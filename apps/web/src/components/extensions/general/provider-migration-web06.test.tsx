// @vitest-environment jsdom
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
  waitFor,
} from "@testing-library/react";
import type { ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { FortnoxTopupView } from "@/extensions/general/arcim-migration/lib/fortnox-topup";
import type { ProviderMigrationIssue } from "@/lib/providers/migration-contract";
import sv from "@/messages/sv.json";
import { FortnoxTopupSwitch } from "./FortnoxTopupSwitch";
import ProviderMigrationIssues, {
  migrationProviderName,
} from "./ProviderMigrationIssues";

// FortnoxTopupSwitch and ProviderMigrationIssues (integrations_core.web.06), ported early for the migration wizard
// at the pin. Accounted had no tests of these components.

async function renderInApp(ui: ReactNode) {
  const root = createRootRoute({ component: () => <>{ui}</> });
  const router = createRouter({
    routeTree: root,
    history: createMemoryHistory({ initialEntries: ["/"] }),
  });
  render(
    <IntlProvider locale="sv" messages={sv} onError={() => {}}>
      <RouterProvider router={router} />
    </IntlProvider>,
  );
  await act(() => router.load());
}

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function view(overrides: Partial<FortnoxTopupView> = {}): FortnoxTopupView {
  return { consentId: "consent-1", enabled: true, lastRun: null, ...overrides };
}

const run = {
  settingChangedAt: "2026-11-01T00:00:00Z",
  startedAt: "2026-11-20T02:00:00Z",
  finishedAt: "2026-11-20T02:05:00Z",
  outcome: "added" as const,
  added: 3,
  skippedDuplicates: 1,
  skippedReversed: 0,
  failures: 0,
  reason: null,
};

describe("FortnoxTopupSwitch", () => {
  it("says the first run is tonight when on and never run", async () => {
    await renderInApp(
      <FortnoxTopupSwitch consentId="consent-1" initial={view()} />,
    );
    expect(screen.getByText("Första hämtningen görs i natt.")).toBeTruthy();
    expect(screen.getByRole("switch").getAttribute("aria-checked")).toBe(
      "true",
    );
  });

  it("names the latest run's vouchers and what it left out", async () => {
    await renderInApp(
      <FortnoxTopupSwitch
        consentId="consent-1"
        initial={view({ lastRun: run })}
      />,
    );
    expect(
      screen.getByText(
        "Senast 2026-11-20: 3 nya verifikationer tillagda. 1 verifikation liknar en bokförd och lades inte till.",
      ),
    ).toBeTruthy();
  });

  it("ignores a view of another connection", async () => {
    await renderInApp(
      <FortnoxTopupSwitch
        consentId="consent-2"
        initial={view({ lastRun: run })}
      />,
    );
    expect(screen.getByRole("switch").getAttribute("aria-checked")).toBe(
      "false",
    );
    expect(
      screen.getByText(/Gäller de räkenskapsår som importerats från Fortnox/),
    ).toBeTruthy();
  });

  it("PUTs the choice and shows the server's answer", async () => {
    const fetchMock = vi.fn(async (_request: Request) =>
      json({ data: view({ enabled: true }) }),
    );
    vi.stubGlobal("fetch", fetchMock);
    const onChanged = vi.fn();
    await renderInApp(
      <FortnoxTopupSwitch
        consentId="consent-1"
        initial={view({ enabled: false })}
        onChanged={onChanged}
      />,
    );
    fireEvent.click(screen.getByRole("switch"));
    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1));
    const request = fetchMock.mock.calls[0]![0];
    expect(request.method).toBe("PUT");
    expect(new URL(request.url).pathname).toBe(
      "/extensions/ext/arcim-migration/fortnox-topup",
    );
    expect(await request.json()).toEqual({
      consentId: "consent-1",
      enabled: true,
    });
    expect(screen.getByText("Första hämtningen görs i natt.")).toBeTruthy();
  });
});

function issue(
  overrides: Partial<ProviderMigrationIssue>,
): ProviderMigrationIssue {
  return {
    id: "i-1",
    resource: "salesInvoices",
    source_id: "src-1",
    error_code: "MIGRATION_INVOICE_NUMBER_TAKEN",
    error_phase: null,
    imported: false,
    target_id: null,
    repeated: false,
    label: null,
    voucher: null,
    review: null,
    ...overrides,
  };
}

describe("ProviderMigrationIssues", () => {
  it("names the provider by its display name", () => {
    expect(migrationProviderName("bjornlunden")).toBe("Björn Lundén");
    expect(migrationProviderName("other")).toBe("other");
    expect(migrationProviderName(null)).toBe("");
  });

  it("renders nothing without issues", async () => {
    await renderInApp(
      <div data-testid="host">
        <ProviderMigrationIssues
          issues={[]}
          provider="fortnox"
          total={0}
          truncated={false}
        />
      </div>,
    );
    expect(screen.getByTestId("host").childElementCount).toBe(0);
  });

  it("groups by reason, folds past eight and links a record that reached the books", async () => {
    const missing = Array.from({ length: 10 }, (_, i) =>
      issue({
        id: `m-${i}`,
        label: {
          number: `${100 + i}`,
          date: null,
          amount: null,
          currency: null,
          party: null,
        },
      }),
    );
    const imported = issue({
      id: "imp-1",
      imported: true,
      target_id: "inv-9",
      label: {
        number: "900",
        date: null,
        amount: null,
        currency: null,
        party: null,
      },
    });
    await renderInApp(
      <ProviderMigrationIssues
        issues={[...missing, imported]}
        provider="fortnox"
        total={12}
        truncated
      />,
    );
    expect(screen.getByText("Inte importerade (10)")).toBeTruthy();
    expect(screen.getByText("Kundfaktura 107")).toBeTruthy();
    expect(screen.queryByText("Kundfaktura 108")).toBeNull();
    fireEvent.click(screen.getByText("Visa 2 till"));
    expect(screen.getByText("Kundfaktura 109")).toBeTruthy();
    const link = screen.getByText("Kundfaktura 900").closest("a")!;
    expect(link.getAttribute("href")).toBe("/invoices/inv-9");
    expect(link.getAttribute("target")).toBe("_blank");
  });
});
