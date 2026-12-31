// @vitest-environment jsdom
import { QueryClientProvider } from "@tanstack/react-query";
import {
  createMemoryHistory,
  createRootRoute,
  createRouter,
  RouterContextProvider,
} from "@tanstack/react-router";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { Component, type ComponentType, type ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ArkivDocumentRow } from "@/lib/arkiv/document-row";
import type { AgreementListItem, AgreementRecordView } from "@/lib/arkiv/views";
import sv from "@/messages/sv.json";
import { makeQueryClient } from "@/providers/react-query";
import { Route as AgreementRoute } from "@/routes/_app/arkiv/avtal/$id";
import { Route as AgreementsRoute } from "@/routes/_app/arkiv/avtal/index";
import { Route as DocumentRoute } from "@/routes/_app/arkiv/dokument/$id";
import { Route as ReviewRoute } from "@/routes/_app/arkiv/granska";
import { Route as HistoryRoute } from "@/routes/_app/arkiv/historik";
import { Route as HomeRoute } from "@/routes/_app/arkiv/index";
import { Route as SigningRequestsRoute } from "@/routes/_app/arkiv/signeringar";

/** The Arkiv pages of arkiv.web.01 and arkiv.web.02, which no Accounted test renders: the 404 gate, and what each page reads and shows. */

const api = vi.hoisted(() => ({
  answers: {} as Record<string, () => Response>,
  calls: [] as string[],
}));
vi.mock("@/lib/extensions/api-fetch", () => ({
  apiFetch: async (path: string) => {
    api.calls.push(path);
    const answer = api.answers[path] ?? api.answers[path.split("?")[0]];
    return answer ? answer() : new Response("{}", { status: 500 });
  },
}));
const openApiFile = vi.hoisted(() => vi.fn());
vi.mock("@/lib/bookkeeping/api-file", () => ({ openApiFile }));
const state = vi.hoisted(() => ({ context: null as unknown, canWrite: true }));
vi.mock("@/lib/dashboard/query", () => ({
  dashboardContextQuery: () => ({
    queryKey: ["dashboard-context"],
    queryFn: async () => state.context,
  }),
}));
vi.mock("@/lib/hooks/use-can-write", () => ({
  useCanWrite: () => ({ canWrite: state.canWrite }),
}));
vi.mock("@/contexts/CompanyContext", () => ({
  useCompanyOptional: () => null,
}));
vi.mock("@/components/arkiv/DocumentRecord", () => ({
  DocumentRecord: (props: object) => (
    <pre data-testid="record">{JSON.stringify(props)}</pre>
  ),
}));
vi.mock("@/components/arkiv/UploadDrop", () => ({
  UploadDrop: () => <i data-testid="drop" />,
}));

/** What the page threw: notFound() reaches the router as an object with isNotFound. */
class Catch extends Component<{ children: ReactNode }, { error: unknown }> {
  override state = { error: null as unknown };
  static getDerivedStateFromError(error: unknown) {
    return { error };
  }
  override render() {
    const { error } = this.state;
    if (!error) return this.props.children;
    return (
      <p>
        {(error as { isNotFound?: boolean }).isNotFound ? "404" : String(error)}
      </p>
    );
  }
}

async function show(
  route: { options: { component?: unknown } },
  url = "/arkiv",
) {
  const Page = route.options.component as ComponentType & {
    preload?: () => Promise<unknown>;
  };
  await Page.preload?.();
  const history = createMemoryHistory({ initialEntries: [url] });
  const router = createRouter({ routeTree: createRootRoute(), history });
  await act(async () => {
    render(
      <QueryClientProvider client={makeQueryClient()}>
        <IntlProvider locale="sv" messages={sv}>
          <RouterContextProvider router={router as never}>
            <Catch>
              <Page />
            </Catch>
          </RouterContextProvider>
        </IntlProvider>
      </QueryClientProvider>,
    );
  });
  return history;
}

const data = (body: unknown) => () => Response.json({ data: body });
const gate = (section: boolean, brain: boolean) => ({
  navGate: { arkivEnabled: section, arkivBrainEnabled: brain },
});

const agreement: AgreementListItem = {
  id: "a1",
  kind: "rental",
  title: "Hyresavtal Vasagatan 12",
  status: "active",
  counterparty: { party_id: "p1", name: "Fastighets AB" },
  amount: 12500,
  currency: "SEK",
  period: "monthly",
  starts_on: "2026-01-01",
  ends_on: "2028-12-31",
  next_payment: null,
  notice_deadline: null,
  end_deadline: null,
  source: { document_id: "d1", file_name: "hyra.pdf", page: 4 },
  duplicate: true,
};
const record: AgreementRecordView = {
  id: "a1",
  kind: "rental",
  title: "Hyresavtal Vasagatan 12",
  status: "active",
  counterparty: { party_id: "p1", name: "Fastighets AB" },
  starts_on: "2026-01-01",
  ends_on: "2028-12-31",
  amount: 12500,
  currency: "SEK",
  period: "monthly",
  source: {
    document_id: "d1",
    file_name: "hyra.pdf",
    page: 4,
    field: "monthly_rent",
    quote: "Hyran är 12 500 kr",
  },
  facts: [
    {
      fact_id: "f1",
      predicate: "monthly_rent",
      label: "Månadshyra",
      value_text: "12 500 kr",
      valid_from: null,
      valid_to: null,
      sys_from: "2026-01-01",
      sys_to: null,
      rank: "normal",
      source_kind: "document",
      source: { document_id: "d1", page: 4, quote: null },
    },
  ],
  history: [],
  obligations: [
    {
      id: "o1",
      kind: "payment",
      due_on: "2020-03-31",
      amount: 12500,
      currency: "SEK",
      estimate: true,
      status: "expected",
      direction: "out",
      transaction_id: null,
    },
  ],
  deadlines: [
    {
      id: "dl1",
      title: "Säga upp hyresavtalet",
      due_date: "2028-03-31",
      status: "open",
      page: 7,
    },
  ],
  assets: [],
  documents: [
    { document_id: "d1", file_name: "hyra.pdf", basis: "", method: "" },
    { document_id: "d2", file_name: "bilaga.pdf", basis: "", method: "" },
  ],
  verifikat_count: 3,
};
const row = (n: number): ArkivDocumentRow => ({
  document_id: `d${n}`,
  created_at: "2026-02-01T10:00:00Z",
  file_name: `kvitto-${n}.pdf`,
  mime_type: "application/pdf",
  file_size_bytes: 1,
  title: `Kvitto ${n}`,
  document_date: "2026-02-01",
  doc_type: "receipt",
  page_count: 1,
  counterparty: "Clas Ohlson",
  amount: 99.5,
  currency: "SEK",
  period: null,
  linked: {
    journal_entry_id: "j",
    voucher: "A12",
    agreement_id: null,
    expected: 0,
    held: false,
    unclassified: false,
    reading: false,
  },
  href: `/arkiv/dokument/d${n}`,
});

beforeEach(() => {
  vi.clearAllMocks();
  vi.spyOn(console, "error").mockImplementation(() => {});
  api.answers = {
    "/arkiv/documents/folders": data({ total: 0, folders: [] }),
    "/arkiv/agreements": data([agreement]),
    "/arkiv/agreements/a1": data(record),
    "/arkiv/history": data({ events: [] }),
    "/arkiv/review": data({ held: [], unclassified: [], fields: [] }),
    "/arkiv/findings": data([]),
  };
  api.calls = [];
  state.context = gate(true, true);
  state.canWrite = true;
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("the rollout gate", () => {
  const pages = {
    home: HomeRoute,
    history: HistoryRoute,
    agreements: AgreementsRoute,
    review: ReviewRoute,
    signingRequests: SigningRequestsRoute,
  };
  it.each([
    ["home", gate(false, true)],
    ["history", gate(false, true)],
    ["agreements", gate(true, false)],
    ["review", gate(false, false)],
    ["signingRequests", gate(false, true)],
    ["home", { shell: "no_company" }],
  ] as const)("%s answers 404 outside it", async (name, context) => {
    state.context = context;
    await show(pages[name]);
    expect(await screen.findByText("404")).toBeTruthy();
    expect(api.calls).toEqual([]);
  });

  it("the questions open with either half", async () => {
    state.context = gate(true, false);
    await show(ReviewRoute);
    expect(await screen.findByText(sv.arkiv.review_all_clear)).toBeTruthy();
  });
});

describe("/arkiv/dokument/$id", () => {
  it.each([
    ["/arkiv/dokument/d1?page=7", 7],
    ["/arkiv/dokument/d1?page=07", null],
    ["/arkiv/dokument/d1", null],
  ])("%s opens at page %s", async (url, initialPage) => {
    vi.spyOn(DocumentRoute, "useParams").mockReturnValue({ id: "d1" } as never);
    await show(DocumentRoute, url);
    const shown = await screen.findByTestId("record");
    expect(JSON.parse(shown.textContent ?? "")).toEqual({
      documentId: "d1",
      initialPage,
    });
  });
});

describe("/arkiv/avtal", () => {
  it("lists the agreements, and a row opens its page", async () => {
    const history = await show(AgreementsRoute, "/arkiv/avtal");
    const title = await screen.findByText(agreement.title);
    expect(screen.getByText(sv.arkiv.agreement_duplicate_chip)).toBeTruthy();
    fireEvent.click(title);
    expect(history.location.href).toBe("/arkiv/avtal/a1");
  });

  it("the source opens the file at the page, not the row", async () => {
    const history = await show(AgreementsRoute, "/arkiv/avtal");
    fireEvent.click(await screen.findByTitle("hyra.pdf"));
    expect(openApiFile).toHaveBeenCalledWith("/documents/d1/inline#page=4", {
      newTab: true,
    });
    expect(history.location.href).toBe("/arkiv/avtal");
  });

  it("says when the search has no hits and clears it", async () => {
    await show(AgreementsRoute, "/arkiv/avtal");
    await screen.findByText(agreement.title);
    const search = screen.getByPlaceholderText(sv.arkiv.search_agreements);
    fireEvent.change(search, { target: { value: "billeasing" } });
    expect(screen.queryByText(agreement.title)).toBeNull();
    fireEvent.click(screen.getByText(sv.common.clear_search));
    expect(screen.getByText(agreement.title)).toBeTruthy();
  });

  it("a failed read can be tried again", async () => {
    const good = api.answers["/arkiv/agreements"];
    delete api.answers["/arkiv/agreements"];
    await show(AgreementsRoute, "/arkiv/avtal");
    const retry = await screen.findByText(sv.common.retry);
    api.answers["/arkiv/agreements"] = good;
    fireEvent.click(retry);
    expect(await screen.findByText(agreement.title)).toBeTruthy();
  });
});

describe("/arkiv/avtal/$id", () => {
  beforeEach(() => {
    vi.spyOn(AgreementRoute, "useParams").mockReturnValue({
      id: "a1",
    } as never);
  });

  it("shows the facts, the payments, the dates and what refers to it", async () => {
    await show(AgreementRoute, "/arkiv/avtal/a1");
    expect(await screen.findByText("Månadshyra")).toBeTruthy();
    // An expected payment past its day waits, and an estimate is starred.
    const due = screen.getByText("2020-03-31").closest("tr") as HTMLElement;
    expect(within(due).getByText(sv.arkiv.obligation_waiting)).toBeTruthy();
    expect(within(due).getByText(/mars/)).toBeTruthy();
    expect(within(due).getByText(/\*$/)).toBeTruthy();
    expect(screen.getByText("Hyran är 12 500 kr")).toBeTruthy();
    expect(screen.getByText("Säga upp hyresavtalet")).toBeTruthy();
    const other = screen
      .getAllByText("bilaga")
      .map((e) => e.closest("a")?.getAttribute("href"));
    expect(other).toContain("/arkiv/dokument/d2");
    fireEvent.click(
      screen.getByText("s. 7", { selector: "a" }) as HTMLAnchorElement,
    );
    expect(openApiFile).toHaveBeenCalledWith("/documents/d1/inline#page=7", {
      newTab: true,
    });
  });

  it("tells a missing agreement from a failed read", async () => {
    api.answers["/arkiv/agreements/a1"] = () =>
      new Response("{}", { status: 404 });
    await show(AgreementRoute, "/arkiv/avtal/a1");
    expect(await screen.findByText(sv.arkiv.agreement_not_found)).toBeTruthy();
    cleanup();
    delete api.answers["/arkiv/agreements/a1"];
    await show(AgreementRoute, "/arkiv/avtal/a1");
    expect(await screen.findByText(sv.common.retry)).toBeTruthy();
  });
});

describe("/arkiv/historik", () => {
  it("one line per event, with who, what and the document", async () => {
    api.answers["/arkiv/history"] = data({
      events: [
        {
          id: "e1",
          at: "2026-02-01T10:00:00Z",
          kind: "typed",
          actor: { kind: "arkiv", label: null },
          document: { id: "d1", file_name: "kvitto.pdf" },
          detail: "receipt",
        },
      ],
    });
    await show(HistoryRoute, "/arkiv/historik");
    const link = await screen.findByText("kvitto.pdf");
    expect(link.getAttribute("href")).toBe("/arkiv/dokument/d1");
    const line = link.closest("li")?.textContent ?? "";
    expect(line).toContain(sv.arkiv.history_actor_arkiv);
    expect(line).toContain(sv.arkiv.history_event_typed);
    expect(line).toContain(sv.arkiv.types.receipt);
  });

  it("says when nothing has happened", async () => {
    await show(HistoryRoute, "/arkiv/historik");
    expect(await screen.findByText(sv.arkiv.history_empty)).toBeTruthy();
  });
});

describe("/arkiv/signeringar", () => {
  it("lists the requests without the brain, and where signing is not open", async () => {
    state.context = gate(true, false);
    api.answers["/signing/availability"] = data({ offered: false });
    api.answers["/signing-requests"] = data([]);
    await show(SigningRequestsRoute, "/arkiv/signeringar");
    expect(await screen.findByText(sv.signing.list_empty_title)).toBeTruthy();
    expect(
      screen.getByRole("heading", { name: sv.signing.list_title }),
    ).toBeTruthy();
    expect(screen.queryByText(sv.signing.upload_for_signing)).toBeNull();
  });
});

describe("/arkiv/granska", () => {
  it("without the brain's findings the page asks the document questions alone", async () => {
    api.answers["/arkiv/findings"] = () => new Response("{}", { status: 404 });
    await show(ReviewRoute, "/arkiv/granska");
    expect(await screen.findByText(sv.arkiv.review_all_clear)).toBeTruthy();
  });

  it("any other failure can be tried again", async () => {
    delete api.answers["/arkiv/findings"];
    await show(ReviewRoute, "/arkiv/granska");
    expect(await screen.findByText(sv.common.retry)).toBeTruthy();
    expect(screen.queryByText(sv.arkiv.review_all_clear)).toBeNull();
  });
});

describe("/arkiv", () => {
  const folders = data({
    total: 42,
    folders: [
      {
        key: "receipts",
        count: 40,
        types: [{ doc_type: "receipt", count: 40 }],
      },
      { key: "untyped", count: 2, types: [] },
    ],
  });

  it("small folders load on arrival, a large one when it opens, a page at a time", async () => {
    api.answers["/arkiv/documents/folders"] = folders;
    api.answers["/arkiv/documents"] = () =>
      Response.json({ data: [], next_offset: null });
    api.answers["/arkiv/documents?folder=receipts&offset=0&limit=25"] = () =>
      Response.json({
        data: Array.from({ length: 25 }, (_, i) => row(i)),
        next_offset: 25,
      });
    api.answers["/arkiv/documents?folder=receipts&offset=25&limit=25"] = () =>
      Response.json({
        data: Array.from({ length: 15 }, (_, i) => row(25 + i)),
        next_offset: null,
      });
    await show(HomeRoute);
    const heading = await screen.findByText(sv.arkiv.folder_receipts);
    await waitFor(() =>
      expect(
        api.calls.filter((c) => c.startsWith("/arkiv/documents?")),
      ).toEqual(["/arkiv/documents?folder=untyped&offset=0&limit=25"]),
    );
    const details = heading.closest("details") as HTMLDetailsElement;
    details.open = true;
    fireEvent(details, new Event("toggle"));
    expect(await screen.findByText("Kvitto 0")).toBeTruthy();
    expect(screen.queryByText("Kvitto 25")).toBeNull();
    fireEvent.click(screen.getByText("Visa 15 till"));
    expect(await screen.findByText("Kvitto 39")).toBeTruthy();
    expect(screen.getByText("Kvitto 0")).toBeTruthy();
    expect(screen.queryByText(/^Visa \d+ till$/)).toBeNull();
  });

  it("?q= opens the page searching, and one document's pages make one row", async () => {
    const hit = (page: number) => ({
      record_ref: "document:d1",
      kind: "document",
      title: "Låneavtal",
      subtitle: null,
      snippet: `ränta <b>5</b> procent ${page}`,
      page,
      href: `/arkiv/dokument/d1?page=${page}`,
      source_href: `/api/documents/d1/inline#page=${page}`,
    });
    const fact = {
      ...hit(3),
      record_ref: "fact:f1",
      kind: "fact",
      title: "Ränta",
      snippet: null,
    };
    api.answers["/arkiv/search"] = data({
      query: "ränta",
      hits: [hit(6), hit(2), fact],
      count: 3,
    });
    await show(HomeRoute, "/arkiv?q=r%C3%A4nta");
    const title = await screen.findByText("Låneavtal");
    expect(title.getAttribute("href")).toBe("/arkiv/dokument/d1");
    expect(api.calls).toEqual(["/arkiv/search?q=r%C3%A4nta"]);
    const item = title.closest("li") as HTMLElement;
    expect(
      within(item)
        .getAllByText(/^s\. \d$/)
        .map((a) => a.getAttribute("href")),
    ).toEqual(["/arkiv/dokument/d1?page=2", "/arkiv/dokument/d1?page=6"]);
    expect(within(item).getByText("5").tagName).toBe("MARK");
    // A fact's page opens the original file there.
    fireEvent.click(screen.getByText("s. 3"));
    expect(openApiFile).toHaveBeenCalledWith("/documents/d1/inline#page=3", {
      newTab: true,
    });
  });

  it("?upload opens the drop zone, and nothing for a viewer", async () => {
    const history = await show(HomeRoute, "/arkiv?upload");
    expect(await screen.findByTestId("drop")).toBeTruthy();
    expect(history.location.href).toBe("/arkiv");
    cleanup();
    state.canWrite = false;
    const viewer = await show(HomeRoute, "/arkiv?upload");
    const button = await screen.findByTitle(sv.arkiv.viewer_disabled_tooltip);
    expect(viewer.location.href).toBe("/arkiv?upload");
    expect((button as HTMLButtonElement).disabled).toBe(true);
    expect(screen.queryByTestId("drop")).toBeNull();
  });
});
