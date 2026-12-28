// @vitest-environment jsdom
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { PdfCanvasPreview } from "@/components/invoices/PdfCanvasPreview";

/** Fortknox-only cases: the renderer against a stand-in pdf.js, since jsdom has no canvas to draw on. */

const pdfjs = vi.hoisted(() => ({
  getDocument: vi.fn(),
  VerbosityLevel: { ERRORS: 0 },
}));
vi.mock("unpdf/pdfjs", () => pdfjs);

const originalResizeObserver = globalThis.ResizeObserver;

beforeEach(() => {
  pdfjs.getDocument.mockReset();
  globalThis.ResizeObserver = class {
    constructor(private readonly callback: ResizeObserverCallback) {}
    observe() {
      this.callback(
        [
          { contentRect: { width: 200, height: 100 } },
        ] as unknown as ResizeObserverEntry[],
        this as unknown as ResizeObserver,
      );
    }
    unobserve() {}
    disconnect() {}
  } as unknown as typeof ResizeObserver;
});

afterEach(() => {
  cleanup();
  globalThis.ResizeObserver = originalResizeObserver;
});

function file() {
  return {
    arrayBuffer: async () => new TextEncoder().encode("%PDF").buffer,
  } as unknown as Blob;
}

function openPdf(pages: number) {
  const drawn = vi.fn(() => ({ promise: Promise.resolve(), cancel: vi.fn() }));
  pdfjs.getDocument.mockReturnValue({
    promise: Promise.resolve({
      numPages: pages,
      getPage: async () => ({
        getViewport: ({ scale }: { scale: number }) => ({
          width: 100 * scale,
          height: 200 * scale,
        }),
        render: drawn,
      }),
    }),
    destroy: vi.fn(async () => {}),
  });
  return drawn;
}

describe("PdfCanvasPreview rendering", () => {
  it.each([
    ["width", "200px", "400px"],
    ["page", "50px", "100px"],
  ] as const)(
    "draws every page, fitted to the %s",
    async (fit, width, height) => {
      const drawn = openPdf(2);
      const { container } = render(
        <PdfCanvasPreview file={file()} fit={fit} title="Faktura" />,
      );
      await waitFor(() =>
        expect(container.querySelectorAll("canvas")).toHaveLength(2),
      );
      expect(drawn).toHaveBeenCalledTimes(2);
      const canvas = container.querySelector("canvas");
      expect(canvas?.style.width).toBe(width);
      expect(canvas?.style.height).toBe(height);
      expect(screen.getByRole("img", { name: "Faktura" })).toBeTruthy();
    },
  );

  it("shows the fallback when pdf.js cannot open the file", async () => {
    pdfjs.getDocument.mockReturnValue({
      promise: Promise.reject(new Error("InvalidPDFException")),
      destroy: vi.fn(async () => {}),
    });
    const { container } = render(
      <PdfCanvasPreview
        file={file()}
        fit="page"
        title="Faktura"
        fallback={<a href="blob:x">Öppna</a>}
      />,
    );
    expect(await screen.findByText("Öppna")).toBeTruthy();
    expect(container.querySelector("canvas")).toBeNull();
  });
});
