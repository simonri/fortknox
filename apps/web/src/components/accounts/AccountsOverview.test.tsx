// @vitest-environment jsdom
import { focusManager, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, describe, expect, it, vi } from "vitest";
import sv from "@/messages/sv.json";
import { makeQueryClient } from "@/providers/react-query";
import AccountsOverview from "./AccountsOverview";

const apiFetch = vi.hoisted(() => vi.fn());

vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
vi.mock("@/lib/reference-data/hooks", () => ({
  useCashAccounts: () => ({ cashAccounts: [] }),
}));
vi.mock("@/components/auth/HrefLink", () => ({
  Link: ({ href, children }: { href: string; children: ReactNode }) => (
    <a href={href}>{children}</a>
  ),
}));

function renderWith(queryClient = makeQueryClient()) {
  render(
    <QueryClientProvider client={queryClient}>
      <IntlProvider locale="sv" messages={sv} onError={() => {}}>
        <AccountsOverview />
      </IntlProvider>
    </QueryClientProvider>,
  );
  return queryClient;
}

afterEach(() => {
  cleanup();
  apiFetch.mockReset();
});

// The app's own client (makeQueryClient): its defaults retry a status-less Error, never refetch on focus and
// keep data fresh for 30 s; the query spells out SWR's defaults over them.
describe("AccountsOverview on the app's QueryClient", () => {
  it("shows load_failed on the first failed read, without retrying", async () => {
    apiFetch.mockImplementation(
      async () => new Response("{}", { status: 404 }),
    );
    renderWith();

    expect(await screen.findByText("Kontona kunde inte hämtas.")).toBeTruthy();
    expect(apiFetch).toHaveBeenCalledTimes(1);
  });

  it("reads again on window focus and on a remount, as SWR revalidated", async () => {
    apiFetch.mockImplementation(
      async () =>
        new Response(JSON.stringify({ data: { accounts: [] } }), {
          status: 200,
        }),
    );
    const queryClient = renderWith();
    expect(await screen.findByText(/Inga konton kopplade än/)).toBeTruthy();
    expect(apiFetch).toHaveBeenCalledTimes(1);

    act(() => {
      focusManager.setFocused(false);
      focusManager.setFocused(true);
    });
    await waitFor(() => expect(apiFetch).toHaveBeenCalledTimes(2));
    focusManager.setFocused(undefined);

    cleanup();
    renderWith(queryClient);
    await waitFor(() => expect(apiFetch).toHaveBeenCalledTimes(3));
  });
});
