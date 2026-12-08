// @vitest-environment jsdom
/**
 * IntentLink warms its target on intent: the target route's loader runs on hover, with the search the href carries,
 * for a plain path as for one with a query string and hash.
 */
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
} from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { IntentLink } from "./intent-link";

async function renderLink(href: string) {
  const loader = vi.fn((_ctx: { location: { search: unknown } }) => null);
  const root = createRootRoute({ component: Outlet });
  const router = createRouter({
    routeTree: root.addChildren([
      createRoute({
        getParentRoute: () => root,
        path: "/",
        component: () => <IntentLink href={href}>Fakturor</IntentLink>,
      }),
      createRoute({
        getParentRoute: () => root,
        path: "/invoices",
        loader,
        component: () => <p>Fakturalistan</p>,
      }),
    ]),
    history: createMemoryHistory({ initialEntries: ["/"] }),
  });
  render(<RouterProvider router={router} />);
  await act(() => router.load());
  return loader;
}

describe("IntentLink", () => {
  afterEach(cleanup);

  it("warms a plain path on hover", async () => {
    const loader = await renderLink("/invoices");
    expect(loader).not.toHaveBeenCalled();
    await act(async () => {
      fireEvent.mouseEnter(await screen.findByText("Fakturor"));
    });
    await vi.waitFor(() => expect(loader).toHaveBeenCalledTimes(1));
  });

  it("warms a path with a query string and hash, search parsed", async () => {
    const loader = await renderLink("/invoices?status=draft#x");
    const link = await screen.findByText("Fakturor");
    expect(link.getAttribute("href")).toBe("/invoices?status=draft#x");
    await act(async () => {
      fireEvent.mouseEnter(link);
    });
    await vi.waitFor(() => expect(loader).toHaveBeenCalledTimes(1));
    expect(loader.mock.calls[0]?.[0].location.search).toEqual({
      status: "draft",
    });
  });
});
