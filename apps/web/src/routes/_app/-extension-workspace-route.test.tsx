// @vitest-environment jsdom
import { QueryClientProvider } from "@tanstack/react-query";
import type { RouteComponent } from "@tanstack/react-router";
import { cleanup, render, waitFor } from "@testing-library/react";
import { Component, type ReactNode, Suspense } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ExtensionWorkspaceLoading } from "@/components/extensions/ExtensionWorkspaceLoading";
import sv from "@/messages/sv.json";
import { makeQueryClient } from "@/providers/react-query";
import { Route } from "@/routes/_app/e/$sector/$slug";

/**
 * What /e/[sector]/[slug] draws for each answer of GET /e/{sector}/{slug} (workspace.web.01). The decision itself, over
 * every case of Accounted's inbox-routes.test.ts, is services/api's test_extension_page_route.py.
 */
const mocks = vi.hoisted(() => ({
  apiFetch: vi.fn(),
  replace: vi.fn(),
  query: "",
  pathname: "/e/general/shopify",
}));
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch: mocks.apiFetch }));
vi.mock("@/lib/navigation/app-router", async (original) => ({
  ...(await original<typeof import("@/lib/navigation/app-router")>()),
  useAppRouter: () => ({ replace: mocks.replace }),
}));
vi.mock("@/lib/navigation/use-search-params", () => ({
  useSearchParams: () => new URLSearchParams(mocks.query),
  usePathname: () => mocks.pathname,
}));
vi.mock("@/contexts/CompanyContext", () => ({
  useCompany: () => ({ company: { id: "company-1" } }),
}));
vi.mock("@/lib/dashboard/query", () => ({
  dashboardContextQuery: () => ({
    queryKey: ["context"],
    queryFn: async () => ({ user: { id: "user-1" } }),
  }),
}));
vi.mock("@/lib/extensions/catalog", async (original) => ({
  ...(await original<typeof import("@/lib/extensions/catalog")>()),
  extensionCatalogQuery: () => ({
    queryKey: ["catalog"],
    queryFn: async () => ({
      extensions: [{ sector: "general", slug: "shopify", name: "Shopify" }],
      workspaces: [],
      appName: "Fortknox",
    }),
  }),
}));
vi.mock("@/components/extensions/ExtensionWorkspaceLoader", () => ({
  default: (props: { sector: string; slug: string; userId: string }) => (
    <p>{`workspace ${props.sector}/${props.slug} ${props.userId}`}</p>
  ),
}));
vi.mock("@/components/extensions/ExtensionSandboxLockState", () => ({
  ExtensionSandboxLockState: (props: Record<string, string>) => (
    <p>{`lock ${props.title} | ${props.description} | ${props.note} | ${props.ctaLabel}`}</p>
  ),
}));

class Boundary extends Component<
  { children: ReactNode },
  { error: { isNotFound?: boolean } | null }
> {
  state = { error: null as { isNotFound?: boolean } | null };
  static getDerivedStateFromError(error: { isNotFound?: boolean }) {
    return { error };
  }
  render() {
    if (this.state.error)
      return <p>{this.state.error.isNotFound ? "not found" : "error"}</p>;
    return this.props.children;
  }
}

function wrap(children: ReactNode) {
  return render(
    <QueryClientProvider client={makeQueryClient()}>
      <IntlProvider locale="sv" messages={sv}>
        <Boundary>
          <Suspense>{children}</Suspense>
        </Boundary>
      </IntlProvider>
    </QueryClientProvider>,
  );
}

const definition = {
  sector: "general",
  slug: "shopify",
  name: "Manifestnamn",
  description: "Manifesttext",
  icon: "Inbox",
};

async function open(answer: object, slug = "shopify") {
  vi.spyOn(Route, "useParams").mockReturnValue({
    sector: "general",
    slug,
  } as never);
  mocks.apiFetch.mockResolvedValue(
    new Response(JSON.stringify({ data: answer })),
  );
  const Page = Route.options.component as RouteComponent & {
    preload?: () => Promise<unknown>;
  };
  await Page.preload?.();
  return wrap(<Page />);
}

const t = sv.extensions as Record<string, string>;

describe("/e/$sector/$slug", () => {
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    vi.clearAllMocks();
    mocks.query = "";
    mocks.pathname = "/e/general/shopify";
  });

  it("opens the workspace for the signed-in user", async () => {
    const view = await open({ shown: "workspace", href: null, definition });
    expect(
      await view.findByText("workspace general/shopify user-1"),
    ).toBeTruthy();
    expect(mocks.apiFetch).toHaveBeenCalledWith("/e/general/shopify", {
      cache: "no-store",
    });
  });

  it("hands the page's own query on and follows the redirect, query and all", async () => {
    mocks.query = "fokus=item-1&fokus=item-2&ref=x";
    await open(
      { shown: "redirect", href: "/inkorg?fokus=item-1", definition: null },
      "invoice-inbox",
    );
    await waitFor(() =>
      expect(mocks.replace).toHaveBeenCalledWith("/inkorg?fokus=item-1"),
    );
    expect(mocks.apiFetch.mock.calls[0]?.[0]).toBe(
      "/e/general/invoice-inbox?fokus=item-1&fokus=item-2&ref=x",
    );
  });

  it("is not found for an extension the deployment does not have", async () => {
    const view = await open({
      shown: "not_found",
      href: null,
      definition: null,
    });
    expect(await view.findByText("not found")).toBeTruthy();
  });

  it("says why the sandbox locks it, in the translated name", async () => {
    const view = await open({ shown: "sandbox_lock", href: null, definition });
    const name = t.ext_shopify_name as string;
    expect(
      await view.findByText(
        `lock ${(t.sandbox_locked_title as string).replace("{name}", name)} | ${t.ext_shopify_description} | ${t.sandbox_locked_note} | ${t.sandbox_locked_cta}`,
      ),
    ).toBeTruthy();
  });

  it("blocks a workspace whose capability is off, and offers no upgrade", async () => {
    const view = await open(
      { shown: "paywall", href: null, definition },
      "nytt-tillagg",
    );
    // A slug with no translation yet falls back to the manifest.
    expect(await view.findByText("Manifestnamn")).toBeTruthy();
    expect(view.container.querySelector("a[href*=billing]")).toBeNull();
    expect(view.container.textContent).not.toContain("workspace ");
  });

  it("waits in the workspace's own frame", async () => {
    expect(Route.options.pendingComponent).toBe(ExtensionWorkspaceLoading);
    const view = wrap(<ExtensionWorkspaceLoading />);
    expect(await view.findByText("Shopify")).toBeTruthy();
    cleanup();
    mocks.pathname = "/e/general/invoice-inbox";
    const inbox = wrap(<ExtensionWorkspaceLoading />);
    expect(inbox.container.querySelector("header.border-b")).toBeTruthy();
  });
});
