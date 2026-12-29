import { describe, expect, it } from "vitest";
import {
  hasSIEFileExtension,
  lacksFileExtension,
  SIE_FILE_EXTENSIONS,
  SIE_FILE_EXTENSIONS_EN,
  SIE_FILE_EXTENSIONS_SV,
} from "./sie-file-extensions";

// The cases of Accounted's sie-file-extensions.test.ts that read the web copy; the API's are in
// test_sie_import_helpers.py.
describe("SIE file extensions", () => {
  it("accepts every SIE extension, case-insensitively", () => {
    expect(SIE_FILE_EXTENSIONS).toEqual([".se", ".sie", ".si"]);
    for (const extension of SIE_FILE_EXTENSIONS) {
      expect(hasSIEFileExtension(`bokforing${extension}`)).toBe(true);
      expect(hasSIEFileExtension(`BOKFORING${extension.toUpperCase()}`)).toBe(
        true,
      );
    }
  });

  it("rejects other extensions", () => {
    for (const filename of [
      "bokforing.txt",
      "bokforing.zip",
      "bokforing.sie.zip",
      "bokforing",
      ".se.pdf",
    ]) {
      expect(hasSIEFileExtension(filename)).toBe(false);
    }
  });

  it("tells a file saved without an extension from one with another extension", () => {
    for (const filename of [
      "bokforing",
      "Bokföring 2025",
      "export 2024-12-31",
      "SIE4 export.",
    ]) {
      expect(lacksFileExtension(filename), filename).toBe(true);
    }
    for (const filename of [
      "bokforing.se",
      "bokforing.si",
      "bokforing.txt",
      "bokforing.zip",
      "bokforing.pdf",
    ]) {
      expect(lacksFileExtension(filename), filename).toBe(false);
    }
  });

  it("names every accepted extension in the sv and en sentences", () => {
    for (const extension of SIE_FILE_EXTENSIONS) {
      expect(SIE_FILE_EXTENSIONS_SV).toContain(extension);
      expect(SIE_FILE_EXTENSIONS_EN).toContain(extension);
    }
  });
});
