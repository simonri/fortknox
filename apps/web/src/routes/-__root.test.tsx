// @vitest-environment jsdom
import {
  createMemoryHistory,
  createRoute,
  createRouter,
  RouterProvider,
} from "@tanstack/react-router";
import { waitFor } from "@testing-library/react";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Route as rootRoute } from "./__root";

// Accounted's app/error.tsx sat inside the root layout, around {children}: a page or layout error below the root
// renders the app-wide fallback while <html lang>, the stylesheets, the body class and the providers stay mounted.

// Vitest serves CSS as an empty module; the build gives the stylesheet's hashed URL.
vi.mock("../styles.css?url", () => ({ default: "/assets/styles.css" }));

let root: Root | null = null;

(
  globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }
).IS_REACT_ACT_ENVIRONMENT = true;

beforeEach(() => {
  // jsdom has no matchMedia; the theme provider and the toaster read the colour scheme through it.
  window.matchMedia = (query: string) =>
    ({
      matches: false,
      media: query,
      onchange: null,
      addListener: () => {},
      removeListener: () => {},
      addEventListener: () => {},
      removeEventListener: () => {},
      dispatchEvent: () => false,
    }) as MediaQueryList;
  // The fallback's one-shot auto-reload already claimed for this path: render the manual fallback.
  window.sessionStorage.setItem(
    `accounted:app-error-reloaded:${window.location.pathname}`,
    "1",
  );
  vi.spyOn(console, "error").mockImplementation(() => {});
  vi.spyOn(console, "warn").mockImplementation(() => {});
});

afterEach(() => {
  act(() => root?.unmount());
  root = null;
  vi.restoreAllMocks();
  window.sessionStorage.clear();
});

function Boom(): never {
  throw new Error("skalet sprack");
}

async function mountAt(path: string) {
  const app = createRoute({
    getParentRoute: () => rootRoute,
    id: "_app",
    component: Boom,
  });
  const page = createRoute({
    getParentRoute: () => app,
    path: "/",
    component: () => <p>Sidan</p>,
  });
  const ok = createRoute({
    getParentRoute: () => rootRoute,
    path: "/ok",
    component: () => <p>Inloggning</p>,
  });
  const router = createRouter({
    routeTree: rootRoute.addChildren([app.addChildren([page]), ok]),
    history: createMemoryHistory({ initialEntries: [path] }),
  });
  await act(async () => {
    await router.load();
  });
  await act(async () => {
    root = createRoot(document);
    root.render(<RouterProvider router={router} />);
  });
  return router;
}

describe("root layout error boundary", () => {
  it("keeps the document, the stylesheet and the providers when a child route throws", async () => {
    await mountAt("/");

    await waitFor(() =>
      expect(document.body.textContent).toContain("Något gick fel"),
    );
    expect(document.body.textContent).not.toContain("Sidan");
    expect(document.documentElement.getAttribute("lang")).toBe("sv");
    expect(document.body.className).toBe("antialiased");
    expect(
      document.head.querySelector(
        'link[rel="stylesheet"][href="/assets/styles.css"]',
      ),
    ).not.toBeNull();
    expect(document.head.querySelector('link[rel="manifest"]')).not.toBeNull();
    // The Toaster (inside every provider) is still mounted beside the fallback.
    expect(
      document.body.querySelector(
        '[role="region"][aria-label^="Notifications"]',
      ),
    ).not.toBeNull();
  });

  it("does not emit a robots meta tag (Accounted's root layout set none)", async () => {
    await mountAt("/ok");

    await waitFor(() =>
      expect(document.body.textContent).toContain("Inloggning"),
    );
    expect(document.head.querySelector('meta[name="robots"]')).toBeNull();
  });
});
