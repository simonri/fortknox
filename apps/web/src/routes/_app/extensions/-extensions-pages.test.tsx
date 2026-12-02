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
// render from the registry (GET /extensions/catalog here): the cards and their links, the redirect of the old sector
// URL, the Open button only for an extension with a workspace, the tables read in the app's words, the {appName}
// parameter, and notFound() for an unknown slug.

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
  const page = (path: string, options: object) =>
    createRoute({
      getParentRoute: () => root,
      path,
      ...(options as { component?: () => React.ReactNode }),
    });
  const router = createRouter({
    routeTree: root.addChildren([
      page("/extensions", { component: IndexRoute.options.component }),
      page("/extensions/$sector", {
        beforeLoad: SectorRoute.options.beforeLoad,
      }),
      page("/extensions/$sector/$extension", {
        component: DetailRoute.options.component,
      }),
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

  it("lists every enabled extension in one list, whatever its sector", async () => {
    await renderAt("/extensions", {
      ...CATALOG,
      sectors: [
        { ...CATALOG.sectors[0], extensions: [tic] },
        {
          // Accounted ships only the general sector; the list does not depend on it.
          slug: "restaurant" as never,
          name: "Restaurang",
          icon: "Utensils",
          description: "Restaurang",
          extensions: [{ ...unmapped, sector: "restaurant" as never }],
        },
      ],
    });

    expect(await screen.findByText("Bolagsuppgifter")).toBeTruthy();
    expect(hrefOf("Nytt tillägg")).toBe("/extensions/restaurant/nytt-tillagg");
    expect(screen.queryByText("Restaurang")).toBeNull();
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
  it.each(["/extensions/general", "/extensions/okand"])(
    "keeps the old link %s working by redirecting to /extensions",
    async (path) => {
      const router = await renderAt(path);

      expect(await screen.findByText("Bolagsuppgifter")).toBeTruthy();
      expect(router.state.location.pathname).toBe("/extensions");
    },
  );
});

describe("/extensions/$sector/$extension", () => {
  it("renders the definition with the Open button and the tables it reads in the app's words", async () => {
    await renderAt("/extensions/general/tic");

    expect(
      await screen.findByText(sv.extensions.ext_tic_long_description),
    ).toBeTruthy();
    expect(hrefOf("Öppna")).toBe("/e/general/tic");
    expect(screen.getByText("Använder bokföringsdata")).toBeTruthy();
    expect(
      screen.getByText("Läser från: företagsinställningar, kunder"),
    ).toBeTruthy();
    // The sector breadcrumb is gone with the sector page.
    expect(screen.queryByText("Generella verktyg")).toBeNull();
  });

  it("leaves out a table without a word, and drops the line when none has one", async () => {
    await renderAt("/extensions/general/tic", {
      ...CATALOG,
      sectors: [
        {
          ...CATALOG.sectors[0],
          extensions: [{ ...tic, readsCoreTables: ["bank_accounts"] }],
        },
      ],
    });

    expect(
      await screen.findByText(sv.extensions.ext_tic_long_description),
    ).toBeTruthy();
    expect(screen.queryByText(/Läser från/)).toBeNull();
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
