// @vitest-environment jsdom

import { QueryClientProvider } from "@tanstack/react-query";
import {
  createMemoryHistory,
  createRootRoute,
  createRouter,
  type RouteComponent,
  RouterProvider,
} from "@tanstack/react-router";
import {
  cleanup,
  configure,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { registerReferenceQueryClient } from "@/lib/reference-data/invalidate";
import sv from "@/messages/sv.json";
import { makeQueryClient } from "@/providers/react-query";
import { Route as ArticleRoute } from "@/routes/_app/articles/$id";
import { Route as ArticlesRoute } from "@/routes/_app/articles/index";

/** parties.delta.01 (no Accounted test renders these pages): the states the f55bc8614 pin gave the article register
 * and article page, against the API mocked at apiFetch. */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));

const push = vi.hoisted(() => vi.fn());
vi.mock("@/lib/navigation/app-router", () => ({
  useAppRouter: () => ({ push, replace: vi.fn(), refresh: vi.fn() }),
}));
vi.mock("@/lib/navigation/use-search-params", () => ({
  useSearchParams: () => new URLSearchParams(),
  usePathname: () => "/articles",
}));
vi.mock("@/contexts/CompanyContext", async (importOriginal) => {
  const actual =
    await importOriginal<typeof import("@/contexts/CompanyContext")>();
  const value = {
    company: { id: "c1", name: "Testbolaget AB", entity_type: "aktiebolag" },
    role: "owner",
    companies: [],
    isTeamMember: false,
    team: null,
    isSandbox: false,
    capabilities: [],
  };
  return {
    ...actual,
    useCompany: () => value,
    useCompanyOptional: () => value,
  };
});

const article = (overrides: Record<string, unknown> = {}) => ({
  id: "a1",
  article_number: "10",
  name: "Städning",
  name_en: null,
  type: "tjanst",
  unit: "tim",
  price_excl_vat: 500,
  vat_rate: 25,
  currency: "SEK",
  revenue_account: null,
  cost_price: null,
  ean: null,
  housework_type: null,
  notes: null,
  active: true,
  ...overrides,
});

// The form is a lazy import, which a loaded machine transforms slower than the 1 s default.
configure({ asyncUtilTimeout: 10_000 });
vi.setConfig({ testTimeout: 30_000 });

const answers: Record<string, () => Response> = {};
const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });

function mount(component: RouteComponent, url: string) {
  const client = makeQueryClient();
  registerReferenceQueryClient(client);
  const router = createRouter({
    routeTree: createRootRoute({ component }),
    history: createMemoryHistory({ initialEntries: [url] }),
    defaultNotFoundComponent: component,
  });
  render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <QueryClientProvider client={client}>
        <RouterProvider router={router as never} />
      </QueryClientProvider>
    </IntlProvider>,
  );
}

beforeEach(() => {
  for (const key of Object.keys(answers)) delete answers[key];
  apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
    const key = `${init?.method ?? "GET"} ${path.split("?")[0]}`;
    return answers[key]?.() ?? json({ data: [] });
  });
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.restoreAllMocks();
});

describe("article register", () => {
  const page = ArticlesRoute.options.component as RouteComponent;

  it("marks only an inactive article, with a suffix after its name", async () => {
    answers["GET /articles"] = () =>
      json({
        data: [
          article(),
          article({
            id: "a2",
            article_number: "9",
            name: "Gammal",
            active: false,
          }),
        ],
      });
    mount(page, "/articles");
    const inactive = await screen.findByText("Gammal");
    expect(inactive.closest("tr")?.textContent).toContain(
      sv.articles.status_inactive,
    );
    const active = screen.getByText("Städning").closest("tr");
    expect(active?.textContent).not.toContain(sv.articles.status_inactive);
    expect(screen.getAllByRole("columnheader")).toHaveLength(6);
  });

  it("says a failed first load in place of the rows and retries", async () => {
    let failing = true;
    answers["GET /articles"] = () =>
      failing ? json({}, 500) : json({ data: [article()] });
    mount(page, "/articles");
    const title = await screen.findByText(sv.articles.load_failed_title);
    failing = false;
    fireEvent.click(
      title.closest("section")?.querySelector("button") as HTMLButtonElement,
    );
    expect(await screen.findByText("Städning")).toBeTruthy();
  });

  it("creates in a drawer whose footer submits the form, and refreshes the register", async () => {
    answers["GET /articles"] = () => json({ data: [] });
    answers["POST /articles"] = () => json({ data: article() });
    mount(page, "/articles");
    await screen.findByText(sv.articles.empty_title);
    fireEvent.click(
      screen.getAllByRole("button", { name: sv.articles.new_article })[0],
    );
    const name = await screen.findByLabelText(sv.form_article.name_label);
    const submit = screen.getByRole("button", {
      name: sv.articles.create_submit,
    });
    expect(submit.getAttribute("form")).toBe("create-article-form");
    // The form leaves its own submit row to the drawer.
    expect(
      screen.queryByRole("button", { name: sv.form_article.submit_save }),
    ).toBeNull();
    fireEvent.change(name, { target: { value: "Städning" } });
    answers["GET /articles"] = () => json({ data: [article()] });
    fireEvent.submit(
      document.getElementById("create-article-form") as HTMLFormElement,
    );
    expect((await screen.findAllByText("Städning")).length).toBeGreaterThan(0);
    await waitFor(() =>
      expect(document.getElementById("create-article-form")).toBeNull(),
    );
  });
});

describe("article page", () => {
  const page = ArticleRoute.options.component as RouteComponent;
  beforeEach(() => {
    vi.spyOn(ArticleRoute, "useParams").mockReturnValue({ id: "a1" } as never);
  });

  it("tells an article that does not exist from one that could not be read", async () => {
    answers["GET /articles/a1"] = () => json({}, 404);
    mount(page, "/articles/a1");
    expect(await screen.findByText(sv.article_detail.not_found)).toBeTruthy();
    expect(screen.queryByText(sv.article_detail.load_failed_title)).toBeNull();
    expect(push).not.toHaveBeenCalled();
  });

  it("offers a retry when the read failed", async () => {
    let failing = true;
    answers["GET /articles/a1"] = () =>
      failing ? json({}, 500) : json({ data: article() });
    mount(page, "/articles/a1");
    const title = await screen.findByText(sv.article_detail.load_failed_title);
    failing = false;
    fireEvent.click(
      title.closest("section")?.querySelector("button") as HTMLButtonElement,
    );
    expect(
      await screen.findByRole("heading", { name: "Städning" }),
    ).toBeTruthy();
    expect(push).not.toHaveBeenCalled();
  });
});
