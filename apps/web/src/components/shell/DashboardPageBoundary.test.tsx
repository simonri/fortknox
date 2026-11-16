// @vitest-environment jsdom
import {
  createMemoryHistory,
  createRootRoute,
  createRoute,
  createRouter,
  Outlet,
  RouterProvider,
} from "@tanstack/react-router";
import { act, cleanup, render, screen } from "@testing-library/react";
import { IntlProvider } from "use-intl";
import { afterEach, describe, expect, it, vi } from "vitest";
import { DashboardPageBoundary } from "./DashboardPageBoundary";

// Accounted's (dashboard)/error.tsx and loading.tsx sat inside the layout, around the page: a page that throws or
// suspends keeps the shell up, and an error of the layout itself reaches the app-wide boundary (app/error.tsx).

afterEach(cleanup);

const never = new Promise<never>(() => {});

function Boom(): never {
  throw new Error("sidan sprack");
}

function Suspends(): never {
  throw never;
}

async function renderAt(path: string, { layoutThrows = false } = {}) {
  const root = createRootRoute({
    component: Outlet,
    errorComponent: () => <p>App-fel</p>,
  });
  const layout = createRoute({
    getParentRoute: () => root,
    id: "_app",
    component: () => {
      if (layoutThrows) throw new Error("skalet sprack");
      return (
        <div>
          <nav>Sidomeny</nav>
          <DashboardPageBoundary>
            <Outlet />
          </DashboardPageBoundary>
        </div>
      );
    },
  });
  const router = createRouter({
    routeTree: root.addChildren([
      layout.addChildren([
        createRoute({
          getParentRoute: () => layout,
          path: "/boom",
          component: Boom,
        }),
        createRoute({
          getParentRoute: () => layout,
          path: "/lazy",
          component: Suspends,
        }),
        createRoute({
          getParentRoute: () => layout,
          path: "/ok",
          component: () => <p>Sidan</p>,
        }),
      ]),
    ]),
    history: createMemoryHistory({ initialEntries: [path] }),
  });
  render(
    <IntlProvider locale="sv" messages={{}} onError={() => {}}>
      <RouterProvider router={router} />
    </IntlProvider>,
  );
  await act(() => router.load());
  return router;
}

describe("DashboardPageBoundary", () => {
  it("renders the dashboard error inside the shell when a page throws", async () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    const router = await renderAt("/boom");
    expect(await screen.findByText("Något gick fel")).toBeTruthy();
    expect(screen.getByText("Sidomeny")).toBeTruthy();
    expect(screen.queryByText("App-fel")).toBeNull();
    // A navigation clears the error, as Next's segment boundary did.
    await act(() => router.navigate({ href: "/ok" }));
    expect(await screen.findByText("Sidan")).toBeTruthy();
    expect(screen.queryByText("Något gick fel")).toBeNull();
  });

  it("renders the loading fallback inside the shell when a page suspends", async () => {
    await renderAt("/lazy");
    expect(await screen.findByText("Sidomeny")).toBeTruthy();
    expect(
      document.querySelectorAll(".animate-pulse.bg-muted").length,
    ).toBeGreaterThan(0);
  });

  it("leaves an error of the shell itself to the app-wide boundary", async () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    await renderAt("/ok", { layoutThrows: true });
    expect(await screen.findByText("App-fel")).toBeTruthy();
    expect(screen.queryByText("Något gick fel")).toBeNull();
  });
});
