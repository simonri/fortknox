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
  waitFor,
} from "@testing-library/react";
import type { ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, describe, expect, it, vi } from "vitest";
import { CreditCardIcon } from "@/components/icons";
import type {
  PanelRequestOptions,
  PanelRequestResult,
} from "@/lib/browser/panel-request";
import type {
  FeedSyncOutcome,
  FeedSyncPayload,
} from "@/lib/feed-sync/sync-outcome";
import sv from "@/messages/sv.json";
import {
  FeedConnectorPanel,
  type FeedConnectorPanelProps,
  type FeedPanelConnection,
} from "./FeedConnectorPanel";

// FeedConnectorPanel (integrations_core.web.06). Accounted had no test of the component; these pin the states the
// panel promises (a failed status read never reads as not configured), the absolute API URLs its request helper
// gets, and the one toast per sync outcome.

const toastMock = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast: toastMock }),
  toast: toastMock,
}));

type Request = (
  options: PanelRequestOptions,
) => Promise<PanelRequestResult<unknown>>;

const active: FeedPanelConnection = {
  id: "conn-1",
  status: "active",
  error_message: null,
  connected_at: "2026-11-01T10:00:00Z",
  transaction_sync_enabled: true,
};

function summarize(payload: FeedSyncPayload | null): FeedSyncOutcome {
  const fetched = payload?.transactions?.fetched;
  if (typeof fetched !== "number") return { reason: "unknown" };
  return fetched === 0
    ? { reason: "empty" }
    : {
        reason: "feed",
        values: { fetched, imported: fetched, needsReview: 0 },
      };
}

async function renderPanel(
  request: Request,
  overrides: Partial<
    FeedConnectorPanelProps<FeedPanelConnection, FeedSyncPayload>
  > = {},
  initialEntry = "/import?mode=zettle",
) {
  const ui: ReactNode = (
    <FeedConnectorPanel<FeedPanelConnection, FeedSyncPayload>
      extensionId="zettle"
      namespace="zettle"
      icon={CreditCardIcon}
      request={
        request as FeedConnectorPanelProps<
          FeedPanelConnection,
          FeedSyncPayload
        >["request"]
      }
      syncTimeoutMs={60_000}
      maxBackfillYears={2}
      summarize={summarize}
      identity={() => ({ name: "Kassan", detail: null })}
      lastSyncedAt={() => null}
      renderConnect={() => <p>connect-controls</p>}
      {...overrides}
    />
  );
  const root = createRootRoute({ component: () => <>{ui}</> });
  const router = createRouter({
    routeTree: root,
    history: createMemoryHistory({ initialEntries: [initialEntry] }),
  });
  render(
    <QueryClientProvider client={new QueryClient()}>
      <IntlProvider locale="sv" messages={sv} onError={() => {}}>
        <RouterProvider router={router} />
      </IntlProvider>
    </QueryClientProvider>,
  );
  await act(() => router.load());
  return router;
}

afterEach(() => {
  cleanup();
  toastMock.mockReset();
});

describe("FeedConnectorPanel", () => {
  it("reads the status from the API's absolute extension URL", async () => {
    const request = vi.fn<Request>(async () => ({
      ok: true,
      data: { configured: true, connection: null },
    }));
    await renderPanel(request);
    await waitFor(() => expect(request).toHaveBeenCalled());
    const url = new URL(request.mock.calls[0]![0].url);
    expect(url.pathname).toBe("/extensions/ext/zettle/status");
    expect(request.mock.calls[0]![0].method).toBe("GET");
    expect(await screen.findByText("connect-controls")).toBeTruthy();
    expect(screen.getByText(sv.zettle.description)).toBeTruthy();
  });

  it("says the read failed, never not configured, when the status read fails", async () => {
    const request = vi.fn<Request>(async () => ({
      ok: false,
      reason: "server",
      status: 500,
      message: "boom",
    }));
    await renderPanel(request);
    expect(await screen.findByText(sv.zettle.load_failed)).toBeTruthy();
    expect(screen.queryByText(sv.zettle.not_configured)).toBeNull();
  });

  it("tells an installation without credentials it is not configured", async () => {
    const request = vi.fn<Request>(async () => ({
      ok: true,
      data: { configured: false },
    }));
    await renderPanel(request);
    expect(await screen.findByText(sv.zettle.not_configured)).toBeTruthy();
    expect(screen.queryByText("connect-controls")).toBeNull();
  });

  it("shows an active connection with its controls and hides the connect controls", async () => {
    const request = vi.fn<Request>(async () => ({
      ok: true,
      data: { configured: true, connection: active },
    }));
    await renderPanel(request);
    expect(await screen.findByText("Kassan")).toBeTruthy();
    expect(screen.getByText(sv.feed_connector.status_active)).toBeTruthy();
    expect(screen.getByText(sv.feed_connector.sync_now)).toBeTruthy();
    expect(
      screen.getByText(sv.feed_connector.transaction_sync_never_synced),
    ).toBeTruthy();
    expect(screen.queryByText("connect-controls")).toBeNull();
  });

  it("syncs the connection and shows one toast with the counts", async () => {
    const request = vi.fn<Request>(async (options) =>
      options.url.endsWith("/sync")
        ? { ok: true, data: { transactions: { fetched: 3 } } }
        : { ok: true, data: { configured: true, connection: active } },
    );
    await renderPanel(request);
    fireEvent.click(await screen.findByText(sv.feed_connector.sync_now));
    await waitFor(() => expect(toastMock).toHaveBeenCalledTimes(1));
    const sync = request.mock.calls.find(([o]) => o.url.endsWith("/sync"))![0];
    expect(new URL(sync.url).pathname).toBe("/extensions/ext/zettle/sync");
    expect(sync.body).toEqual({ connection_id: "conn-1" });
    expect(sync.timeoutMs).toBe(60_000);
    expect(toastMock.mock.calls[0]![0].title).toBe(
      sv.feed_connector.sync_done_title,
    );
    expect(toastMock.mock.calls[0]![0].description).toBe(
      "3 köp hämtade: 3 nya på Ordersidan.",
    );
  });

  it("refuses a backfill without a start date", async () => {
    const request = vi.fn<Request>(async () => ({
      ok: true,
      data: { configured: true, connection: active },
    }));
    await renderPanel(request);
    fireEvent.click(await screen.findByText(sv.feed_connector.backfill_submit));
    expect(toastMock).toHaveBeenCalledWith(
      expect.objectContaining({
        description: sv.feed_connector.backfill_missing_date,
        variant: "destructive",
      }),
    );
    expect(request.mock.calls.some(([o]) => o.url.endsWith("/backfill"))).toBe(
      false,
    );
  });

  it("consumes the OAuth bounce-back and returns to the import mode", async () => {
    const request = vi.fn<Request>(async () => ({
      ok: true,
      data: { configured: true, connection: active },
    }));
    const router = await renderPanel(
      request,
      {},
      "/import?mode=zettle&zettle_connected=true",
    );
    await waitFor(() =>
      expect(toastMock).toHaveBeenCalledWith(
        expect.objectContaining({ title: sv.zettle.connected_toast_title }),
      ),
    );
    await waitFor(() =>
      expect(router.state.location.searchStr).toBe("?mode=zettle"),
    );
  });
});
