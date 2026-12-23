// @vitest-environment jsdom
import { TooltipProvider } from "@fortknox/ui/components/tooltip";
import {
  createMemoryHistory,
  createRootRoute,
  createRouter,
  RouterProvider,
} from "@tanstack/react-router";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import sv from "@/messages/sv.json";
import { VoucherPeekLink } from "./VoucherPeekLink";

/**
 * Fortknox-only cases: Accounted's node tests pin the panel's source, these click through it. A plain click reads the
 * verifikat over the list, a retry reads again, an underlag opens with the bearer token, and closing gives focus back.
 */

const api = vi.hoisted(() => ({
  calls: [] as string[],
  respond: (_path: string): Response => new Response(null, { status: 500 }),
}));
vi.mock("@/lib/extensions/api-fetch", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  apiFetch: async (path: string) => {
    api.calls.push(path);
    return api.respond(path);
  },
}));
const openApiFile = vi.hoisted(() => vi.fn(async () => ({ ok: true })));
vi.mock("@/lib/bookkeeping/api-file", () => ({ openApiFile }));
vi.mock("@/lib/reference-data/hooks", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  useAccounts: () => ({ accounts: [], isLoading: false }),
}));

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });

const ENTRY = {
  id: "entry-1",
  voucher_series: "A",
  voucher_number: 12,
  entry_date: "2026-03-14",
  description: "Kontorsstolar",
  status: "posted",
  source_type: "manual",
  lines: [
    {
      id: "l1",
      account_number: "5410",
      debit_amount: 100,
      credit_amount: 0,
      sort_order: 0,
    },
    {
      id: "l2",
      account_number: "1930",
      debit_amount: 0,
      credit_amount: 100,
      sort_order: 1,
    },
  ],
};

const served = (path: string): Response => {
  if (path === "/bookkeeping/journal-entries/entry-1")
    return json({ data: ENTRY });
  if (path.startsWith("/documents?"))
    return json({ data: [{ id: "doc-1", file_name: "kvitto.pdf" }] });
  if (path.endsWith("/references")) return json({ data: { references: [] } });
  return json({ data: [] });
};

let router: ReturnType<typeof createRouter>;

async function showLink() {
  const node = () => <VoucherPeekLink entryId="entry-1">A12</VoucherPeekLink>;
  router = createRouter({
    routeTree: createRootRoute({ component: node, notFoundComponent: node }),
    history: createMemoryHistory({ initialEntries: ["/"] }),
  }) as never;
  render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <TooltipProvider>
        <RouterProvider router={router as never} />
      </TooltipProvider>
    </IntlProvider>,
  );
  return screen.findByRole("link", { name: "A12" });
}

beforeEach(() => {
  api.calls.length = 0;
  api.respond = served;
  openApiFile.mockClear();
});
afterEach(cleanup);

describe("VoucherPeekLink", () => {
  it("reads the verifikat in a panel on a plain click, without leaving the list", async () => {
    const link = await showLink();
    expect(api.calls).toEqual([]);
    fireEvent.click(link);
    expect(await screen.findByText("Kontorsstolar")).toBeTruthy();
    expect(screen.getByRole("dialog")).toBeTruthy();
    expect(router.state.location.pathname).toBe("/");
    expect(
      screen
        .getByRole("link", { name: sv.voucher_peek.open_full })
        .getAttribute("href"),
    ).toBe("/bookkeeping/entry-1");
  });

  it("leaves a modified click to the browser", async () => {
    const link = await showLink();
    expect(fireEvent.click(link, { ctrlKey: true })).toBe(true);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(api.calls).toEqual([]);
  });

  it("opens an underlag through the authenticated read, in a new tab", async () => {
    fireEvent.click(await showLink());
    const file = await screen.findByRole("link", { name: "kvitto.pdf" });
    expect(fireEvent.click(file)).toBe(false);
    expect(openApiFile).toHaveBeenCalledWith("/documents/doc-1/inline", {
      newTab: true,
    });
  });

  it("reads again on a retry", async () => {
    api.respond = () => json({}, 500);
    fireEvent.click(await showLink());
    await screen.findByText(sv.journal_detail.error_load_failed);
    api.respond = served;
    fireEvent.click(screen.getByRole("button", { name: sv.common.retry }));
    expect(await screen.findByText("Kontorsstolar")).toBeTruthy();
  });

  it("gives focus back to the link when the panel closes", async () => {
    const link = await showLink();
    fireEvent.click(link);
    await screen.findByText("Kontorsstolar");
    fireEvent.click(screen.getByRole("button", { name: sv.common.close }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await waitFor(() => expect(document.activeElement).toBe(link));
  });
});
