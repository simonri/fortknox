// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  createMemoryHistory,
  createRootRoute,
  createRoute,
  createRouter,
  Outlet,
  RouterProvider,
} from "@tanstack/react-router";
import { act, cleanup, render, screen } from "@testing-library/react";
import { Suspense } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, describe, expect, it } from "vitest";
import {
  type ExtensionCatalog,
  extensionCatalogQuery,
} from "@/lib/extensions/catalog";
import type { ExtensionDefinition } from "@/lib/extensions/types";
import sv from "@/messages/sv.json";
import { Route as DetailRoute } from "./$sector/$extension";
import { Route as SectorRoute } from "./$sector/index";
import { Route as IndexRoute } from "./index";

// Accounted's three /extensions pages were server components with no tests of their own. These cases pin what they
// render from the registry (GET /extensions/catalog here): the cards and their links, the breadcrumb, the Open
// button only for an extension with a workspace, the {appName} parameter, and notFound() for an unknown slug.

afterEach(cleanup);

const tic: ExtensionDefinition = {
  slug: "tic",
  name: "Bolagsuppgifter",
  sector: "general",
  category: "operations",
  icon: "Building2",
  dataPattern: "core",
  description: "manifestets beskrivning",
  longDescription: "manifestets långa beskrivning",
  readsCoreTables: ["company_settings", "customers"],
};
const cloudBackup: ExtensionDefinition = {
  slug: "cloud-backup",
  name: "Molnbackup",
  sector: "general",
  category: "import",
  icon: "Cloud",
  dataPattern: "manual",
  description: "manifestets beskrivning",
  longDescription: "manifestets långa beskrivning",
};
const unmapped: ExtensionDefinition = {
  slug: "nytt-tillagg",
  name: "Nytt tillägg",
  sector: "general",
  category: "reports",
  icon: "Puzzle",
  dataPattern: "both",
  description: "Beskrivning ur manifestet",
  longDescription: "Lång beskrivning ur manifestet",
  readsCoreTables: [],
};

const CATALOG: ExtensionCatalog = {
  sectors: [
    {
      slug: "general",
      name: "Generella verktyg",
      icon: "Layers",
      description: "Verktyg som passar alla verksamheter",
      extensions: [tic, cloudBackup, unmapped],
    },
  ],
  workspaces: ["general/cloud-backup", "general/tic"],
  appName: "Siffra",
};

async function renderAt(path: string, catalog: ExtensionCatalog = CATALOG) {
  const queryClient = new QueryClient();
  queryClient.setQueryData(extensionCatalogQuery().queryKey, catalog);
  const root = createRootRoute({
    component: () => (
      <Suspense fallback={<p>Laddar</p>}>
        <Outlet />
      </Suspense>
    ),
    notFoundComponent: () => <p>Sidan hittades inte</p>,
  });
  const page = (path: string, component: unknown) =>
    createRoute({
      getParentRoute: () => root,
      path,
      component: component as () => React.ReactNode,
    });
  const router = createRouter({
    routeTree: root.addChildren([
      page("/extensions", IndexRoute.options.component),
      page("/extensions/$sector", SectorRoute.options.component),
      page("/extensions/$sector/$extension", DetailRoute.options.component),
    ]),
    history: createMemoryHistory({ initialEntries: [path] }),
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

function hrefOf(text: string): string | null {
  return screen.getByText(text).closest("a")?.getAttribute("href") ?? null;
}

describe("/extensions", () => {
  it("lists the general sector's extensions with translated names and links to their detail pages", async () => {
    await renderAt("/extensions");

    expect(await screen.findByText("Tillägg")).toBeTruthy();
    expect(screen.getByText("Generella verktyg")).toBeTruthy();
    expect(hrefOf("Bolagsuppgifter")).toBe("/extensions/general/tic");
    // A slug with no translation key falls back to the manifest's name and description.
    expect(hrefOf("Nytt tillägg")).toBe("/extensions/general/nytt-tillagg");
    expect(screen.getByText("Beskrivning ur manifestet")).toBeTruthy();
    expect(screen.getByText("Verktyg")).toBeTruthy(); // category_operations
  });

  it("hides the industry section while no other sector ships extensions", async () => {
    await renderAt("/extensions");

    await screen.findByText("Tillägg");
    expect(screen.queryByText(sv.extensions.industry_tools)).toBeNull();
  });

  it("renders the page with no extensions on a core-only build", async () => {
    await renderAt("/extensions", {
      ...CATALOG,
      sectors: [{ ...CATALOG.sectors[0], extensions: [] }],
      workspaces: [],
    });

    expect(await screen.findByText("Generella verktyg")).toBeTruthy();
    expect(screen.queryByText("Bolagsuppgifter")).toBeNull();
  });
});

describe("/extensions/$sector", () => {
  it("renders the sector with its breadcrumb and its extensions", async () => {
    await renderAt("/extensions/general");

    expect(
      await screen.findByText("Verktyg som passar alla verksamheter"),
    ).toBeTruthy();
    expect(hrefOf("Tillägg")).toBe("/extensions");
    expect(hrefOf("Bolagsuppgifter")).toBe("/extensions/general/tic");
  });

  it("is not found for an unknown sector", async () => {
    await renderAt("/extensions/okand");

    expect(await screen.findByText("Sidan hittades inte")).toBeTruthy();
  });
});

describe("/extensions/$sector/$extension", () => {
  it("renders the definition with the breadcrumb, the Open button and the tables it reads", async () => {
    await renderAt("/extensions/general/tic");

    expect(
      await screen.findByText(sv.extensions.ext_tic_long_description),
    ).toBeTruthy();
    expect(hrefOf("Tillägg")).toBe("/extensions");
    expect(hrefOf("Generella verktyg")).toBe("/extensions/general");
    expect(hrefOf("Öppna")).toBe("/e/general/tic");
    expect(screen.getByText("Använder bokföringsdata")).toBeTruthy();
    expect(
      screen.getByText("Läser från: company_settings, customers"),
    ).toBeTruthy();
  });

  it("passes the request's app name into a long description that names it", async () => {
    await renderAt("/extensions/general/cloud-backup");

    const text = sv.extensions.ext_cloud_backup_long_description.replace(
      "{appName}",
      "Siffra",
    );
    expect(await screen.findByText(text)).toBeTruthy();
  });

  it("has no Open button for an extension without a workspace and falls back to the manifest texts", async () => {
    await renderAt("/extensions/general/nytt-tillagg");

    expect(
      await screen.findByText("Lång beskrivning ur manifestet"),
    ).toBeTruthy();
    expect(screen.queryByText("Öppna")).toBeNull();
    // An empty readsCoreTables prints no "Läser från" line.
    expect(screen.queryByText(/Läser från/)).toBeNull();
  });

  it("is not found for an unknown extension", async () => {
    await renderAt("/extensions/general/okand");

    expect(await screen.findByText("Sidan hittades inte")).toBeTruthy();
  });
});
