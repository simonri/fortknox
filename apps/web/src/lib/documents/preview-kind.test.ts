import fs from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";
import {
  documentPreviewKind,
  isUnpreviewableType,
} from "@/lib/documents/preview-kind";

/**
 * Pins the stub to Accounted's src/lib/documents/__tests__/preview-kind.test.ts at the pin (RULINGS ruling 1): every
 * isUnpreviewableType and documentPreviewKind case, and the shared-preview scan for InvoiceInboxWorkspace, this
 * module's viewer. The other four viewers are bookkeeping's, and their scans move with its port.
 */
describe("isUnpreviewableType", () => {
  it("is true only for a recorded type no viewer draws", () => {
    expect(
      isUnpreviewableType(
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
      ),
    ).toBe(true);
    expect(isUnpreviewableType("application/msword")).toBe(true);
    expect(isUnpreviewableType("text/csv")).toBe(true);
  });

  it("is false for what a viewer draws", () => {
    expect(isUnpreviewableType("application/pdf")).toBe(false);
    expect(isUnpreviewableType("image/heic")).toBe(false);
    expect(isUnpreviewableType("text/html")).toBe(false);
  });

  it("is false while the type is unrecorded: the file may still be a PDF or a photo", () => {
    expect(isUnpreviewableType(null)).toBe(false);
    expect(isUnpreviewableType(undefined)).toBe(false);
    expect(isUnpreviewableType("")).toBe(false);
    expect(isUnpreviewableType("application/octet-stream")).toBe(false);
  });
});

describe("documentPreviewKind", () => {
  it("reads the stored type first", () => {
    expect(documentPreviewKind("application/pdf", "kvitto.jpg")).toBe("pdf");
    expect(documentPreviewKind("image/heic", null)).toBe("image");
    expect(documentPreviewKind("text/html")).toBe("html");
    expect(documentPreviewKind("application/zip", "arkiv.pdf")).toBeNull();
  });

  it("falls back to the file name on legacy rows without a usable type", () => {
    expect(documentPreviewKind(null, "Faktura 12.PDF")).toBe("pdf");
    expect(
      documentPreviewKind("application/octet-stream", "IMG_0001.HEIC"),
    ).toBe("image");
    expect(documentPreviewKind("", "kvitto.webp")).toBe("image");
    expect(documentPreviewKind(null, "underlag.xlsx")).toBeNull();
    expect(documentPreviewKind(undefined)).toBeNull();
  });
});

describe("document viewers on the shared preview body", () => {
  it("components/extensions/general/InvoiceInboxWorkspace.tsx", () => {
    const src = fs.readFileSync(
      path.resolve(
        __dirname,
        "../../components/extensions/general/InvoiceInboxWorkspace.tsx",
      ),
      "utf8",
    );
    expect(src).toMatch(/<DocumentPreview(Body)?\b/);
    expect(src).toContain("documentPreviewKind(");
    expect(src).not.toMatch(/<object\b|<embed\b/);
    expect(src).not.toMatch(/function is(Image|Pdf)Type\b/);
  });
});
