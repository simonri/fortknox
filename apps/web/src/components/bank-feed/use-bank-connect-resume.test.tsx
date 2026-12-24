// @vitest-environment jsdom
import {
  createBrowserHistory,
  createRootRoute,
  createRouter,
  type RouterHistory,
  RouterProvider,
} from "@tanstack/react-router";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useSearchParams } from "@/lib/navigation/use-search-params";
import type { OpenPaymentsBank } from "./open-payments-client";
import { useBankConnectResume } from "./use-bank-connect-resume";

/**
 * Fortknox-only cases (banking.web.09; no Accounted test renders the hook), over the router's own browser history:
 * it sees the hook's replaceState, which Next's router did not.
 */

const api = vi.hoisted(() => ({ fetchConnection: vi.fn() }));
vi.mock("./open-payments-client", () => ({
  fetchOpenPaymentsConnection: api.fetchConnection,
}));

const SWEDBANK: OpenPaymentsBank = {
  bic: "SWEDSESS",
  name: "Swedbank",
  logo_url: null,
  decoupled: true,
  redirect: false,
  reached: true,
};
const BANKS = [SWEDBANK];

const open = vi.fn();
const flow = { session: null, isOpen: false, open, close: vi.fn() };
let history: RouterHistory | null = null;

function Page({ enabled }: { enabled: boolean }) {
  useBankConnectResume(flow, enabled, BANKS);
  return <p data-testid="search">{useSearchParams().toString()}</p>;
}

async function arrive(query: string, enabled = true) {
  window.history.replaceState(null, "", `/settings/connections${query}`);
  history = createBrowserHistory();
  const router = createRouter({
    routeTree: createRootRoute({
      component: () => <Page enabled={enabled} />,
      notFoundComponent: () => null,
    }),
    history,
  });
  const view = render(<RouterProvider router={router as never} />);
  await screen.findByTestId("search");
  return view;
}

beforeEach(() => {
  open.mockReset();
  api.fetchConnection.mockReset();
});

afterEach(() => {
  cleanup();
  history?.destroy();
  history = null;
});

describe("useBankConnectResume", () => {
  it("resumes the bank's return once with its result, and drops only its own parameters", async () => {
    await arrive("?tab=bank&bank_connect=c-1&result=error&code=KYC_INVALID");
    await waitFor(() =>
      expect(open).toHaveBeenCalledWith("resume", {
        connectionId: "c-1",
        returned: { result: "error", code: "KYC_INVALID" },
      }),
    );
    await waitFor(() =>
      expect(screen.getByTestId("search").textContent).toBe("tab=bank"),
    );
    expect(window.location.search).toBe("?tab=bank");
    expect(open).toHaveBeenCalledTimes(1);
  });

  it("resumes the reminder link without a return", async () => {
    await arrive("?bank_connect=c-1");
    await waitFor(() =>
      expect(open).toHaveBeenCalledWith("resume", {
        connectionId: "c-1",
        returned: null,
      }),
    );
  });

  it("opens a renewal locked to the row's bank, though the parameters are gone before the row is read", async () => {
    let answer: (row: unknown) => void = () => {};
    api.fetchConnection.mockReturnValue(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    await arrive("?bank_connect=c-1&renew=1");
    await waitFor(() =>
      expect(screen.getByTestId("search").textContent).toBe(""),
    );
    expect(api.fetchConnection).toHaveBeenCalledWith("c-1");
    expect(open).not.toHaveBeenCalled();
    await act(async () => answer({ bic: "SWEDSESS", bank_name: "Swedbank" }));
    expect(open).toHaveBeenCalledExactlyOnceWith("renew", {
      bank: { bic: "SWEDSESS", name: "Swedbank" },
      replaceConnectionId: "c-1",
    });
  });

  it("leaves the bank list open for a renewal whose row cannot be read", async () => {
    api.fetchConnection.mockRejectedValue(new Error("gone"));
    await arrive("?bank_connect=c-1&renew=1");
    await waitFor(() =>
      expect(open).toHaveBeenCalledWith("renew", {
        bank: null,
        replaceConnectionId: "c-1",
      }),
    );
  });

  it("opens no renewal once the page was left", async () => {
    let answer: (row: unknown) => void = () => {};
    api.fetchConnection.mockReturnValue(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    const view = await arrive("?bank_connect=c-1&renew=1");
    await waitFor(() => expect(api.fetchConnection).toHaveBeenCalled());
    view.unmount();
    await act(async () => answer({ bic: "SWEDSESS", bank_name: "Swedbank" }));
    expect(open).not.toHaveBeenCalled();
  });

  it("opens a new connection with the link's bank when the list knows it, the picker otherwise", async () => {
    await arrive("?bank_connect=new&bic=SWEDSESS");
    await waitFor(() =>
      expect(open).toHaveBeenCalledWith("new", {
        bank: {
          bic: "SWEDSESS",
          name: "Swedbank",
          decoupled: true,
          redirect: false,
        },
      }),
    );
    cleanup();
    history?.destroy();
    open.mockReset();
    await arrive("?bank_connect=new&bic=ELLFSESS");
    await waitFor(() =>
      expect(open).toHaveBeenCalledWith("new", { bank: null }),
    );
  });

  it("does nothing while bank reading is not switched on, and leaves the URL alone", async () => {
    await arrive("?bank_connect=c-1", false);
    await act(() => new Promise((resolve) => setTimeout(resolve, 10)));
    expect(open).not.toHaveBeenCalled();
    expect(window.location.search).toBe("?bank_connect=c-1");
  });
});
