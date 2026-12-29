// @vitest-environment jsdom
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
} from "@testing-library/react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import sv from "@/messages/sv.json";
import { SigningDocument } from "./SigningDocument";

/** corporate.web.04 (no Accounted test renders it): the renderer against a stand-in pdf.js and hand-driven observers, since jsdom has neither canvas nor layout. */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
const openApiFile = vi.hoisted(() => vi.fn());
vi.mock("@/lib/bookkeeping/api-file", () => ({ openApiFile }));
const pdfjs = vi.hoisted(() => ({
  getDocument: vi.fn(),
  VerbosityLevel: { ERRORS: 0 },
}));
vi.mock("unpdf/pdfjs", () => pdfjs);

const t = sv.signing_page;
const NEAR = "150% 0px";
const END = "0px 0px -128px 0px";
const observers: Array<{
  margin: string | undefined;
  targets: Element[];
  live: boolean;
  callback: IntersectionObserverCallback;
}> = [];
/** What the browser would report: `target` came into view, or left it, for the observer with this margin. */
const intersect = (margin: string, target: Element, isIntersecting: boolean) =>
  act(async () => {
    for (const o of observers)
      if (o.live && o.margin === margin && o.targets.includes(target))
        o.callback(
          [
            { target, isIntersecting },
          ] as unknown as IntersectionObserverEntry[],
          {} as IntersectionObserver,
        );
  });

const on = {
  onLoaded: vi.fn(),
  onPage: vi.fn(),
  onReachedEnd: vi.fn(),
  onFailed: vi.fn(),
  onOpened: vi.fn(),
};
const destroy = vi.fn(async () => {});
const drawPage = vi.fn(() => ({ promise: Promise.resolve(), cancel: vi.fn() }));
const openPdf = (pages: number) =>
  pdfjs.getDocument.mockReturnValue({
    promise: Promise.resolve({
      numPages: pages,
      getPage: async () => ({
        getViewport: ({ scale }: { scale: number }) => ({
          width: 100 * scale,
          height: 200 * scale,
        }),
        render: drawPage,
      }),
    }),
    destroy,
  });
const show = async () => {
  const view = render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <SigningDocument url="/signera/t/document" fileName="avtal.pdf" {...on} />
    </IntlProvider>,
  );
  await act(async () => {
    await vi.dynamicImportSettled();
  });
  return view;
};
const sheets = () => screen.getAllByRole("img");
const marker = (sheet: Element) => sheet.lastElementChild as Element;

beforeEach(() => {
  observers.length = 0;
  apiFetch.mockImplementation(async () => new Response("%PDF"));
  vi.stubGlobal(
    "IntersectionObserver",
    class {
      private readonly own: (typeof observers)[number];
      constructor(
        callback: IntersectionObserverCallback,
        options?: IntersectionObserverInit,
      ) {
        this.own = {
          margin: options?.rootMargin,
          targets: [],
          live: true,
          callback,
        };
        observers.push(this.own);
      }
      observe(target: Element) {
        this.own.targets.push(target);
      }
      disconnect() {
        this.own.live = false;
      }
    },
  );
  vi.stubGlobal(
    "ResizeObserver",
    class {
      constructor(private readonly callback: ResizeObserverCallback) {}
      observe() {
        this.callback(
          [{ contentRect: { width: 200 } }] as unknown as ResizeObserverEntry[],
          this as unknown as ResizeObserver,
        );
      }
      disconnect() {}
    },
  );
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

describe("SigningDocument", () => {
  it("sizes every sheet before drawing, and draws only the ones near the viewport", async () => {
    openPdf(3);
    await show();
    expect(apiFetch).toHaveBeenCalledWith("/signera/t/document");
    expect(on.onLoaded).toHaveBeenCalledExactlyOnceWith(3);
    expect(sheets().map((s) => s.getAttribute("aria-label"))).toEqual([
      "Sida 1 av 3, avtal.pdf",
      "Sida 2 av 3, avtal.pdf",
      "Sida 3 av 3, avtal.pdf",
    ]);
    expect(sheets()[0].style.aspectRatio).toBe("100 / 200");
    expect(document.querySelectorAll("canvas")).toHaveLength(0);
    await intersect(NEAR, sheets()[1], true);
    const canvas = sheets()[1].querySelector("canvas");
    expect([canvas?.width, canvas?.height]).toEqual([200, 400]);
    expect(document.querySelectorAll("canvas")).toHaveLength(1);
    // Far away again: the bitmap is let go.
    await intersect(NEAR, sheets()[1], false);
    expect(document.querySelectorAll("canvas")).toHaveLength(0);
    expect(canvas?.width).toBe(0);
  });

  it("reaches the end when the bottom of the last page is seen and drawn", async () => {
    openPdf(2);
    await show();
    const last = sheets()[1];
    await intersect(NEAR, sheets()[0], true);
    await intersect(END, marker(last), true);
    expect(on.onReachedEnd).not.toHaveBeenCalled();
    await intersect(NEAR, last, true);
    expect(on.onReachedEnd).toHaveBeenCalledTimes(1);
  });

  it("does not reach the end on the last page drawn alone", async () => {
    openPdf(2);
    await show();
    await intersect(NEAR, sheets()[1], true);
    expect(on.onReachedEnd).not.toHaveBeenCalled();
  });

  it("has read a one-page document once it is drawn", async () => {
    openPdf(1);
    await show();
    expect(on.onReachedEnd).not.toHaveBeenCalled();
    await intersect(NEAR, sheets()[0], true);
    expect(on.onReachedEnd).toHaveBeenCalledTimes(1);
  });

  it("says which page the reader is on, from the sheets' positions", async () => {
    openPdf(3);
    vi.stubGlobal("innerHeight", 800);
    await show();
    const tops = [-900, 300, 1500];
    for (const [i, s] of sheets().entries())
      s.getBoundingClientRect = () => ({ top: tops[i] }) as DOMRect;
    await act(async () => {
      window.dispatchEvent(new Event("scroll"));
      await new Promise((done) => requestAnimationFrame(done));
    });
    expect(on.onPage).toHaveBeenLastCalledWith(2);
  });

  it.each([
    [
      "the route refuses",
      () => apiFetch.mockResolvedValue(new Response("", { status: 500 })),
    ],
    [
      "pdf.js cannot open it",
      () =>
        pdfjs.getDocument.mockReturnValue({
          promise: Promise.reject(new Error("InvalidPDFException")),
          destroy,
        }),
    ],
  ])("offers the file itself when %s", async (_name, breakIt) => {
    openPdf(1);
    breakIt();
    openApiFile.mockResolvedValue({ ok: true, filename: null });
    await show();
    expect(on.onFailed).toHaveBeenCalledTimes(1);
    expect(on.onLoaded).not.toHaveBeenCalled();
    expect(screen.getByText(t.document_no_preview)).toBeTruthy();
    expect(on.onOpened).not.toHaveBeenCalled();
    await act(async () => {
      fireEvent.click(screen.getByRole("link", { name: t.open_document }));
    });
    expect(on.onOpened).toHaveBeenCalledTimes(1);
    expect(openApiFile).toHaveBeenCalledWith("/signera/t/document", {
      newTab: true,
    });
  });

  it("closes the document when the page goes away", async () => {
    openPdf(1);
    const { unmount } = await show();
    expect(destroy).not.toHaveBeenCalled();
    unmount();
    expect(destroy).toHaveBeenCalled();
  });
});
