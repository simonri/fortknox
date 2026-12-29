// @vitest-environment jsdom
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
} from "@testing-library/react";
import type { ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { SigningRequestView } from "@/lib/signing/requests";
import sv from "@/messages/sv.json";
import { SigningRequestsSection } from "./SigningRequestsSection";

/** corporate.web.04 (no Accounted test renders this section): when it shows, the sealing read of a completed request, and what reads it again. */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
vi.mock("@/components/arkiv/DefList", () => ({
  Section: (p: { title: string; help?: string; children: ReactNode }) => (
    <section aria-label={p.title} title={p.help}>
      {p.children}
    </section>
  ),
}));
vi.mock("./SigningRequestCard", () => ({
  SigningRequestCard: (p: {
    request: SigningRequestView;
    available: boolean;
    onChanged: () => void;
  }) => (
    <button type="button" onClick={p.onChanged}>
      {`${p.request.signing_request_id} ${p.request.signed_document_id} ${p.available}`}
    </button>
  ),
}));

const request = (id: string, over: Partial<SigningRequestView> = {}) =>
  ({
    signing_request_id: id,
    state: "open",
    signed_document_id: null,
    evidence_document_id: null,
    ...over,
  }) as SigningRequestView;
const answer = (data: unknown, status = 200) =>
  new Response(JSON.stringify(status === 200 ? { data } : {}), { status });
const serve = (byPath: Record<string, unknown>) =>
  apiFetch.mockImplementation(async (url: string) =>
    url in byPath ? answer(byPath[url]) : answer(null, 500),
  );
const LIST = "/signing-requests?document_id=d1";
const urls = () => apiFetch.mock.calls.map(([url]) => url);
const cards = () =>
  screen.queryAllByRole("button").map((card) => card.textContent);
const ui = (reloadKey?: number) => (
  <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
    <SigningRequestsSection documentId="d1" available reloadKey={reloadKey} />
  </IntlProvider>
);
const show = async () => {
  const view = render(ui());
  await act(async () => {});
  return view;
};

afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

describe("SigningRequestsSection", () => {
  it("shows every request over the document", async () => {
    serve({ [LIST]: [request("r1"), request("r2")] });
    await show();
    const section = screen.getByRole("region", {
      name: sv.signing.section_title,
    });
    expect(section.title).toBe(sv.signing.section_help);
    expect(cards()).toEqual(["r1 null true", "r2 null true"]);
    expect(urls()).toEqual([LIST]);
  });

  it.each([
    ["there is no request", { [LIST]: [] }],
    ["the requests cannot be read", {}],
  ])("stays away when %s", async (_when, byPath) => {
    serve(byPath);
    const { container } = await show();
    expect(urls()).toEqual([LIST]);
    expect(container.innerHTML).toBe("");
  });

  it("asks once for a completed request missing a sealed document, and shows the answer or what it had", async () => {
    const completed = (
      id: string,
      signed: string | null,
      proof: string | null,
    ) =>
      request(id, {
        state: "completed",
        signed_document_id: signed,
        evidence_document_id: proof,
      });
    serve({
      [LIST]: [
        completed("r1", null, null),
        completed("r2", "s2", null),
        completed("r3", "s3", "e3"),
      ],
      "/signing-requests/r1": completed("r1", "s1", "e1"),
    });
    await show();
    expect(urls()).toEqual([
      LIST,
      "/signing-requests/r1",
      "/signing-requests/r2",
    ]);
    expect(cards()).toEqual(["r1 s1 true", "r2 s2 true", "r3 s3 true"]);
  });

  it("reads again after a change and a new request, and keeps the cards when a change's read fails", async () => {
    serve({ [LIST]: [request("r1")] });
    const { rerender } = await show();
    serve({});
    await act(async () => {
      fireEvent.click(screen.getByRole("button"));
    });
    expect(urls()).toHaveLength(2);
    expect(cards()).toEqual(["r1 null true"]);
    serve({ [LIST]: [request("r2"), request("r1")] });
    rerender(ui(1));
    await act(async () => {});
    expect(cards()).toEqual(["r2 null true", "r1 null true"]);
  });
});
