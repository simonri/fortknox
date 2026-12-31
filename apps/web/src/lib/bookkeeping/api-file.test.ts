import { afterEach, describe, expect, it, vi } from "vitest";

const apiFetch = vi.fn();
const saveBlobToDisk = vi.fn();
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
vi.mock("@/lib/browser/download-file", () => ({ saveBlobToDisk }));

const { contentDispositionFilename, openApiFile } = await import("./api-file");

afterEach(() => {
  vi.clearAllMocks();
  vi.unstubAllGlobals();
});

describe("contentDispositionFilename", () => {
  it("reads the quoted filename the year-end routes send", () => {
    expect(
      contentDispositionFilename(
        'attachment; filename="NE_SRU_5560000000_2026.zip"',
      ),
    ).toBe("NE_SRU_5560000000_2026.zip");
    expect(
      contentDispositionFilename('inline; filename="arsredovisning-2025.pdf"'),
    ).toBe("arsredovisning-2025.pdf");
  });

  it("prefers the RFC 5987 form and reads an unquoted name", () => {
    expect(
      contentDispositionFilename(
        "attachment; filename=\"a.zip\"; filename*=UTF-8''%C3%A5rsredovisning.pdf",
      ),
    ).toBe("årsredovisning.pdf");
    expect(contentDispositionFilename("attachment; filename=plain.sru")).toBe(
      "plain.sru",
    );
  });

  it("answers null without a header or a filename", () => {
    expect(contentDispositionFilename(null)).toBeNull();
    expect(contentDispositionFilename("inline")).toBeNull();
  });
});

describe("openApiFile", () => {
  it("saves an attachment under the route's filename", async () => {
    apiFetch.mockResolvedValue(
      new Response("zip", {
        status: 200,
        headers: {
          "Content-Disposition": 'attachment; filename="NE_SRU_1_2026.zip"',
        },
      }),
    );
    const result = await openApiFile(
      "/reports/ne-bilaga?period_id=p1&format=sru",
    );
    expect(apiFetch).toHaveBeenCalledWith(
      "/reports/ne-bilaga?period_id=p1&format=sru",
    );
    expect(result).toEqual({ ok: true, filename: "NE_SRU_1_2026.zip" });
    expect(saveBlobToDisk).toHaveBeenCalledTimes(1);
    expect(saveBlobToDisk.mock.calls[0][1]).toBe("NE_SRU_1_2026.zip");
  });

  it("opens an inline file in the tab it opened inside the click", async () => {
    const tab = { opener: {}, location: { href: "" }, close: vi.fn() };
    const open = vi.fn(() => tab);
    vi.stubGlobal("window", { open });
    vi.stubGlobal("URL", {
      ...URL,
      createObjectURL: vi.fn(() => "blob:pdf"),
      revokeObjectURL: vi.fn(),
    });
    apiFetch.mockResolvedValue(
      new Response("%PDF", {
        status: 200,
        headers: { "Content-Disposition": 'inline; filename="ar.pdf"' },
      }),
    );
    const result = await openApiFile("/x/pdf", { newTab: true });
    expect(open).toHaveBeenCalledWith("", "_blank");
    expect(tab.location.href).toBe("blob:pdf");
    expect(tab.opener).toBeNull();
    expect(tab.close).not.toHaveBeenCalled();
    expect(result).toEqual({ ok: true, filename: "ar.pdf" });
  });

  it("opens an inline PDF at the path's page", async () => {
    const tab = { opener: {}, location: { href: "" }, close: vi.fn() };
    vi.stubGlobal("window", { open: vi.fn(() => tab) });
    vi.stubGlobal("URL", {
      ...URL,
      createObjectURL: vi.fn(() => "blob:pdf"),
      revokeObjectURL: vi.fn(),
    });
    apiFetch.mockResolvedValue(new Response("%PDF", { status: 200 }));
    await openApiFile("/documents/d1/inline#page=4", { newTab: true });
    expect(apiFetch).toHaveBeenCalledWith("/documents/d1/inline");
    expect(tab.location.href).toBe("blob:pdf#page=4");
  });

  it("hands back a failed route's body and closes the tab it opened", async () => {
    const tab = { opener: {}, location: { href: "" }, close: vi.fn() };
    vi.stubGlobal("window", { open: vi.fn(() => tab) });
    apiFetch.mockResolvedValue(
      Response.json(
        { error: { code: "NOT_FOUND", message: "Hittades inte" } },
        { status: 404 },
      ),
    );
    const result = await openApiFile("/x/pdf", { newTab: true });
    expect(result).toEqual({
      ok: false,
      status: 404,
      body: { error: { code: "NOT_FOUND", message: "Hittades inte" } },
    });
    expect(tab.close).toHaveBeenCalled();
    expect(saveBlobToDisk).not.toHaveBeenCalled();
  });
});
