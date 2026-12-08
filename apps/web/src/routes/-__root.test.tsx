// @vitest-environment jsdom
import {
  createMemoryHistory,
  createRoute,
  createRouter,
  notFound,
  Outlet,
  RouterProvider,
} from "@tanstack/react-router";
import { waitFor } from "@testing-library/react";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DashboardPageBoundary } from "@/components/shell/DashboardPageBoundary";
import { useBranding } from "@/lib/branding/brand-context";
import { type HostBrand, NO_HOST_BRAND } from "@/lib/branding/host-brand";
import type { PublicBrand } from "@/lib/branding/public-brand";
import { Route as rootRoute } from "./__root";

// Accounted's app/error.tsx sat inside the root layout, around {children}: a page or layout error below the root
// renders the app-wide fallback while <html lang>, the stylesheets, the body class and the providers stay mounted.

// Vitest serves CSS as an empty module; the build gives the stylesheet's hashed URL.
vi.mock("../styles.css?url", () => ({ default: "/assets/styles.css" }));

// The host's brand (GET /brand): the platform defaults unless a case brands the host.
const hostBrand = vi.hoisted(() => ({
  value: null as {
    brand: PublicBrand | null;
    faviconUrl: string | null;
    fontPair: { display: string; body: string } | null;
  } | null,
}));
vi.mock("@/lib/branding/host-brand", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/branding/host-brand")>()),
  loadHostBrand: async () =>
    hostBrand.value ?? { brand: null, faviconUrl: null, fontPair: null },
}));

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
  hostBrand.value = null;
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
  const branded = createRoute({
    getParentRoute: () => rootRoute,
    path: "/varumarke",
    component: function BrandName() {
      const { appName, logoUrl } = useBranding();
      return (
        <p>
          {appName} {logoUrl ?? "ingen logga"}
        </p>
      );
    },
  });
  // A dashboard-like layout with no notFoundComponent of its own (as the real _app), a page whose loader throws
  // notFound() as a detail page does for an unknown id, and a page that throws it while rendering.
  const shell = createRoute({
    getParentRoute: () => rootRoute,
    id: "_shell",
    component: () => (
      <div>
        <p>Skalet</p>
        <Outlet />
      </div>
    ),
  });
  const missing = createRoute({
    getParentRoute: () => shell,
    path: "/saknas",
    loader: () => {
      throw notFound();
    },
    component: () => <p>Sidan</p>,
  });
  const gone = createRoute({
    getParentRoute: () => shell,
    path: "/borta",
    component: () => {
      throw notFound();
    },
  });
  // The real shell's page boundary (DashboardPageBoundary) around a page that throws notFound() while rendering.
  const panel = createRoute({
    getParentRoute: () => rootRoute,
    id: "_panel",
    component: () => (
      <div>
        <p>Panelskalet</p>
        <DashboardPageBoundary>
          <Outlet />
        </DashboardPageBoundary>
      </div>
    ),
  });
  const panelGone = createRoute({
    getParentRoute: () => panel,
    path: "/panel-borta",
    component: () => {
      throw notFound();
    },
  });
  const router = createRouter({
    routeTree: rootRoute.addChildren([
      app.addChildren([page]),
      ok,
      branded,
      shell.addChildren([missing, gone]),
      panel.addChildren([panelGone]),
    ]),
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

// Accounted's root layout resolved the request host's brand and handed toPublicBrand(brand) to the BrandProvider.
describe("root layout brand", () => {
  it("provides the platform defaults on a host without a brand", async () => {
    await mountAt("/varumarke");

    await waitFor(() =>
      expect(document.body.textContent).toContain("Fortknox ingen logga"),
    );
  });

  it("provides the host's brand to useBranding()", async () => {
    hostBrand.value = { ...NO_HOST_BRAND, brand: SIFFRA };
    await mountAt("/varumarke");

    await waitFor(() =>
      expect(document.body.textContent).toContain(
        "Siffra https://cdn.siffra.se/logo.png",
      ),
    );
  });
});

const SIFFRA: PublicBrand = {
  appName: "Siffra",
  logoUrl: "https://cdn.siffra.se/logo.png",
  supportEmail: "support@siffra.se",
  authEmailFrom: null,
  brandColor: "#2563eb",
  fontKey: "default",
  domain: "app.siffra.se",
};

const LORA = {
  display: "var(--font-lora), Georgia, serif",
  body: "var(--font-source-sans), system-ui, sans-serif",
};

function iconHrefs() {
  return Array.from(document.head.querySelectorAll('link[rel="icon"]')).map(
    (link) => link.getAttribute("href"),
  );
}

async function mountBranded(host: HostBrand | null) {
  hostBrand.value = host;
  await mountAt("/varumarke");
  await waitFor(() =>
    expect(document.body.textContent).toContain(
      host?.brand?.appName ?? "Fortknox",
    ),
  );
}

// Accounted's root layout read the host's brand row for the document head as well: generateMetadata's title and
// appleWebApp.title, the single rel=icon and the <html> font pair style.
describe("root layout branded document head", () => {
  it("titles the document with the host brand's app name", async () => {
    await mountBranded({ ...NO_HOST_BRAND, brand: SIFFRA });

    await waitFor(() =>
      expect(
        Array.from(document.querySelectorAll("title")).map(
          (t) => t.textContent,
        ),
      ).toContain("Siffra"),
    );
    expect(
      document.head
        .querySelector('meta[name="apple-mobile-web-app-title"]')
        ?.getAttribute("content"),
    ).toBe("Siffra");
  });

  it("titles the document with the platform's name on a default host", async () => {
    await mountBranded(null);

    await waitFor(() =>
      expect(
        Array.from(document.querySelectorAll("title")).map(
          (t) => t.textContent,
        ),
      ).toContain("Fortknox"),
    );
    expect(
      document.head
        .querySelector('meta[name="apple-mobile-web-app-title"]')
        ?.getAttribute("content"),
    ).toBe("Fortknox");
  });

  it("uses the brand's favicon for the one rel=icon", async () => {
    await mountBranded({
      brand: SIFFRA,
      faviconUrl: "https://cdn.siffra.se/icon.png",
      fontPair: null,
    });

    await waitFor(() =>
      expect(iconHrefs()).toEqual(["https://cdn.siffra.se/icon.png"]),
    );
  });

  it("falls back to the brand's logo without a favicon", async () => {
    await mountBranded({ ...NO_HOST_BRAND, brand: SIFFRA });

    await waitFor(() =>
      expect(iconHrefs()).toEqual(["https://cdn.siffra.se/logo.png"]),
    );
  });

  it("falls back to the default mark without a favicon or a logo", async () => {
    await mountBranded({
      ...NO_HOST_BRAND,
      brand: { ...SIFFRA, logoUrl: null },
    });

    await waitFor(() => expect(iconHrefs()).toEqual(["/favicon.svg"]));
  });

  it("sets the brand's font pair on <html>", async () => {
    await mountBranded({
      brand: { ...SIFFRA, fontKey: "lora" },
      faviconUrl: null,
      fontPair: LORA,
    });

    const html = document.documentElement;
    expect(html.style.getPropertyValue("--font-display")).toBe(LORA.display);
    expect(html.style.getPropertyValue("--font-body")).toBe(LORA.body);
  });

  it("sets no <html> style without a font pair", async () => {
    await mountBranded({ ...NO_HOST_BRAND, brand: SIFFRA });

    // (The theme provider's color-scheme is its own; the layout adds no font variables.)
    const html = document.documentElement;
    expect(html.style.getPropertyValue("--font-display")).toBe("");
    expect(html.style.getPropertyValue("--font-body")).toBe("");
  });
});

function expectDocumentAndProvidersKept() {
  expect(document.documentElement.getAttribute("lang")).toBe("sv");
  expect(document.body.className).toBe("antialiased");
  expect(
    document.head.querySelector(
      'link[rel="stylesheet"][href="/assets/styles.css"]',
    ),
  ).not.toBeNull();
  expect(
    document.body.querySelector('[role="region"][aria-label^="Notifications"]'),
  ).not.toBeNull();
}

// Accounted's app/not-found.tsx: an address no route answers, or a notFound() no closer boundary claims, renders the
// standalone "Sidan finns inte" page inside the root layout. (dashboard)/not-found.tsx renders a page's notFound()
// inside the shell (DashboardPageBoundary).
const paragraphs = () =>
  Array.from(document.body.querySelectorAll("p")).map((p) => p.textContent);

describe("root layout not-found", () => {
  it("renders the standalone not-found page inside the document for an unmatched URL", async () => {
    await mountAt("/finns-inte");

    await waitFor(() =>
      expect(document.body.querySelector("h1")?.textContent).toBe(
        "Sidan finns inte",
      ),
    );
    expect(document.body.textContent).toContain(
      "Den kan ha tagits bort, eller så pekar länken fel.",
    );
    const back = document.body.querySelector("main a");
    expect(back?.textContent).toBe("Till Att göra");
    expect(back?.getAttribute("href")).toBe("/");
    expect(document.body.textContent).not.toContain(
      "This page could not be found.",
    );
    expectDocumentAndProvidersKept();
  });

  it("keeps the document and the providers when a child loader throws notFound()", async () => {
    await mountAt("/saknas");

    await waitFor(() =>
      expect(document.body.querySelector("h1")?.textContent).toBe(
        "Sidan finns inte",
      ),
    );
    // The page replaces the layout below the root, as Next's root-level not-found did.
    expect(document.body.textContent).not.toContain("Skalet");
    expect(paragraphs()).not.toContain("Sidan");
    expectDocumentAndProvidersKept();
  });

  it("keeps the document and the providers when a page throws notFound() while rendering", async () => {
    await mountAt("/borta");

    await waitFor(() =>
      expect(document.body.querySelector("h1")?.textContent).toBe(
        "Sidan finns inte",
      ),
    );
    expectDocumentAndProvidersKept();
  });

  it("renders a dashboard page's notFound() inside the panel, the shell kept ((dashboard)/not-found.tsx)", async () => {
    await mountAt("/panel-borta");

    await waitFor(() =>
      expect(document.body.textContent).toContain("Sidan finns inte"),
    );
    expect(paragraphs()).toContain("Panelskalet");
    expect(document.body.textContent).toContain("Till Att göra");
    // NotFoundState, not the standalone page: no <main> frame of its own.
    expect(document.body.querySelector("main")).toBeNull();
    expectDocumentAndProvidersKept();
  });

  it("emits Next 16's mobile-web-app-capable for appleWebApp.capable", async () => {
    await mountAt("/ok");

    await waitFor(() =>
      expect(document.body.textContent).toContain("Inloggning"),
    );
    expect(
      document.head
        .querySelector('meta[name="mobile-web-app-capable"]')
        ?.getAttribute("content"),
    ).toBe("yes");
    expect(
      document.head.querySelector('meta[name="apple-mobile-web-app-capable"]'),
    ).toBeNull();
  });
});
