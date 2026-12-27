// @vitest-environment jsdom
// The section while connected filing is unreleased (FORTKNOX_BOLAGSVERKET_FILING_ENABLED unset).
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { IntlProvider } from "use-intl";
import { afterEach, expect, it, vi } from "vitest";
import sv from "@/messages/sv.json";
import { DigitalInlamning, INLAMNING_COMING_SOON } from "./DigitalInlamning";

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
vi.mock("@/components/ui/viewer-lock", () => ({
  useViewerLock: () => ({ canWrite: true, lockedTitle: undefined }),
}));

afterEach(cleanup);

it("is inert under the Kommer snart sign and never asks Bolagsverket", async () => {
  apiFetch.mockResolvedValue(new Response(JSON.stringify({ data: [] })));
  const { container } = render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <DigitalInlamning periodId="p1" />
    </IntlProvider>,
  );

  expect(INLAMNING_COMING_SOON).toBe(true);
  screen.getByText("Kommer snart");
  expect(container.querySelector("[inert]")).not.toBeNull();
  await waitFor(() => expect(apiFetch).toHaveBeenCalled());
  expect(apiFetch.mock.calls.map(([path]) => path)).toEqual([
    "/bookkeeping/fiscal-periods/p1/arsredovisning/versions",
  ]);
});
