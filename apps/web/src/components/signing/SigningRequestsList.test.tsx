// @vitest-environment jsdom
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import type { ComponentProps } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { SigningRequestView } from "@/lib/signing/requests";
import sv from "@/messages/sv.json";
import { SigningRequestsList } from "./SigningRequestsList";

/** corporate.web.04 (no Accounted test renders this list): the rows, the filter, the fold-out, each empty state, and a read that fails before and after the first. */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
const availability = vi.hoisted(() => ({
  value: { offered: true, available: true, arsredovisning: false, known: true },
}));
vi.mock("./use-signing-availability", () => ({
  useSigningAvailability: () => availability.value,
}));
vi.mock("@/components/auth/HrefLink", () => ({
  Link: (props: ComponentProps<"a">) => <a {...props} />,
}));
vi.mock("@tanstack/react-router", () => ({
  Link: ({ to, ...props }: ComponentProps<"a"> & { to: string }) => (
    <a href={to} {...props} />
  ),
  useRouter: () => ({}),
}));
vi.mock("./SigningRequestCard", () => ({
  SigningRequestState: ({ request }: { request: SigningRequestView }) => (
    <span>{request.state}</span>
  ),
  SigningRequestCard: (p: {
    request: SigningRequestView;
    available: boolean;
    showHeading?: boolean;
    onChanged: () => void;
  }) => (
    <div data-testid="card">
      {`${p.request.signing_request_id} ${p.available} ${p.showHeading}`}
      <button type="button" onClick={p.onChanged}>
        changed
      </button>
    </div>
  ),
}));

const t = sv.signing;
const ALL = { offered: true, available: true, arsredovisning: false };
const request = (id: string, title: string, names: string[]) =>
  ({
    signing_request_id: id,
    title,
    state: "open",
    document_id: `doc-${id}`,
    created_at: "2026-10-01T08:00:00Z",
    signers: names.map((name) => ({ name })),
  }) as SigningRequestView;
const TWO = [
  request("r1", "Protokoll", ["Anna", "Bo"]),
  request("r2", "Avtal", ["Cia"]),
];
const answer = (data: unknown, status = 200) =>
  new Response(JSON.stringify(status === 200 ? { data } : {}), { status });
const urls = () => apiFetch.mock.calls.map(([url]) => url);
const ui = (props: ComponentProps<typeof SigningRequestsList> = {}) => (
  <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
    <SigningRequestsList {...props} />
  </IntlProvider>
);
const show = async (props?: ComponentProps<typeof SigningRequestsList>) => {
  const view = render(ui(props));
  await act(async () => {});
  return view;
};
const click = async (name: string) => {
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name }));
  });
};
const filterBy = async (name: string) => {
  const control = screen.getByLabelText(t.filter_label);
  await act(async () => {
    fireEvent.click(within(control).getByText(name));
  });
};
const text = () => document.body.textContent;

beforeEach(() => {
  availability.value = { ...ALL, known: true };
  apiFetch.mockImplementation(async () => answer(TWO));
});
afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

describe("SigningRequestsList", () => {
  it("lists each request: the document, who is asked, when, where it stands", async () => {
    await show();
    expect(urls()).toEqual(["/signing-requests"]);
    const rows = screen.getAllByRole("row").slice(1);
    expect(
      rows.map((row) =>
        within(row)
          .getAllByRole("cell")
          .map((cell) => cell.textContent),
      ),
    ).toEqual([
      ["Protokoll", "Anna, Bo", "2026-10-01", "open", ""],
      ["Avtal", "Cia", "2026-10-01", "open", ""],
    ]);
    expect(
      screen.getByRole("link", { name: "Protokoll" }).getAttribute("href"),
    ).toBe("/arkiv/dokument/doc-r1");
  });

  it("folds one row open at a time to its card, without a second heading", async () => {
    await show();
    expect(screen.queryByTestId("card")).toBeNull();
    await click("Visa Protokoll");
    expect(screen.getByTestId("card").textContent).toContain("r1 true false");
    await click("Visa Avtal");
    expect(screen.getAllByTestId("card")).toHaveLength(1);
    expect(screen.getByTestId("card").textContent).toContain("r2");
    await click("Dölj Avtal");
    expect(screen.queryByTestId("card")).toBeNull();
  });

  it("lets a sent request be chased without the plan, not without the feature", async () => {
    availability.value = { ...ALL, available: false, known: true };
    const { unmount } = await show();
    await click("Visa Protokoll");
    expect(screen.getByTestId("card").textContent).toContain("r1 true");
    unmount();
    availability.value = { ...availability.value, offered: false };
    await show();
    await click("Visa Protokoll");
    expect(screen.getByTestId("card").textContent).toContain("r1 false");
  });

  it("reads again when a request changed or the page sent one", async () => {
    const { rerender } = await show();
    await click("Visa Protokoll");
    await click("changed");
    expect(urls()).toHaveLength(2);
    expect(screen.getByTestId("card")).toBeTruthy();
    rerender(ui({ reloadSignal: 1 }));
    await act(async () => {});
    expect(urls()).toHaveLength(3);
  });

  it("filters by status and folds the open row", async () => {
    await show();
    await click("Visa Protokoll");
    for (const [label, status] of [
      [t.filter_open, "open"],
      [t.filter_completed, "completed"],
      [t.filter_declined, "declined"],
      [t.filter_cancelled, "cancelled"],
    ] as const) {
      await filterBy(label);
      expect(urls().at(-1)).toBe(`/signing-requests?status=${status}`);
    }
    expect(screen.queryByTestId("card")).toBeNull();
    await filterBy(t.filter_all);
    expect(urls().at(-1)).toBe("/signing-requests");
  });

  it("drops the old filter's rows before the new ones are read", async () => {
    await show();
    apiFetch.mockImplementation(async () => answer(null, 500));
    await filterBy(t.filter_open);
    expect(text()).not.toContain("Protokoll");
    expect(text()).toContain(t.list_load_failed);
  });

  it("keeps the newest filter's answer when an older one lands late", async () => {
    let late: (res: Response) => void = () => {};
    apiFetch.mockImplementationOnce(
      () =>
        new Promise<Response>((resolve) => {
          late = resolve;
        }),
    );
    await show();
    await filterBy(t.filter_open);
    await act(async () => late(answer([request("r9", "Gammal", [])])));
    expect(text()).toContain("Protokoll");
    expect(text()).not.toContain("Gammal");
  });

  it.each([
    ["the archive", {}, t.list_empty_body, t.list_empty_action, "/arkiv"],
    [
      "the plan",
      { available: false },
      t.list_empty_needs_plan,
      t.list_empty_plan_action,
      "/settings/billing",
    ],
    [
      "nothing where signing is not opened",
      { offered: false, available: false },
      t.list_empty_not_offered,
      null,
      null,
    ],
    [
      "the archive until the availability is known",
      { offered: false, available: false, known: false },
      t.list_empty_body,
      t.list_empty_action,
      "/arkiv",
    ],
  ] as const)(
    "points an empty list to %s",
    async (_to, over, body, action, href) => {
      availability.value = { ...availability.value, ...over };
      apiFetch.mockImplementation(async () => answer([]));
      await show();
      expect(text()).toContain(t.list_empty_title);
      expect(text()).toContain(body);
      const link = screen.queryByRole("link");
      expect(link?.textContent ?? null).toBe(action);
      expect(link?.getAttribute("href") ?? null).toBe(href);
    },
  );

  it("offers the page's own primary first, and names an empty filter", async () => {
    apiFetch.mockImplementation(async () => answer([]));
    await show({
      emptyOffer: { description: "Ladda upp", action: <b>Knapp</b> },
    });
    expect(text()).toContain("Ladda uppKnapp");
    expect(text()).not.toContain(t.list_empty_body);
    await filterBy(t.filter_declined);
    expect(text()).toContain(t.list_empty_filtered_title);
  });

  it("offers a retry when the first read fails", async () => {
    apiFetch.mockImplementationOnce(async () => answer(null, 500));
    await show();
    expect(text()).toContain(t.list_load_failed);
    await click(sv.common.retry);
    expect(text()).not.toContain(t.list_load_failed);
    expect(text()).toContain("Protokoll");
  });

  it("keeps the rows when a refresh fails, under one line the page's notice replaces", async () => {
    const { rerender } = await show();
    apiFetch.mockImplementation(async () => answer(null, 500));
    rerender(ui({ reloadSignal: 1 }));
    await act(async () => {});
    expect(text()).toContain("Protokoll");
    expect(text()).toContain(sv.common.refresh_failed);
    rerender(ui({ reloadSignal: 1, notice: <p>Laddar upp</p> }));
    expect(text()).toContain("Laddar upp");
    expect(text()).not.toContain(sv.common.refresh_failed);
    rerender(ui({ reloadSignal: 1 }));
    apiFetch.mockImplementation(async () => answer(TWO));
    await click(sv.common.retry);
    expect(text()).not.toContain(sv.common.refresh_failed);
  });
});
