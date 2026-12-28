import { describe, expect, it } from "vitest";
import {
  isLegalPersonOrgNumber,
  swedishNumberKind,
  toRedovisare12,
} from "./org-number";

describe("swedishNumberKind", () => {
  it.each([
    ["556012-5790", "legal_person"],
    ["165560125790", "legal_person"],
    ["8001011234", "person"],
    ["198001011234", "person"],
    ["195560125790", "none"],
    ["168001011234", "none"],
    ["BE5560125790", "none"],
    ["", "none"],
    [null, "none"],
  ])("reads %s as %s", (raw, kind) => {
    expect(swedishNumberKind(raw)).toBe(kind);
    expect(isLegalPersonOrgNumber(raw)).toBe(kind === "legal_person");
  });
});

const AB_10 = "5560125790";
const EF_10 = "8001011231";

describe("toRedovisare12", () => {
  it("prefixes 16 for aktiebolag", () => {
    expect(toRedovisare12(AB_10, "aktiebolag")).toBe("165560125790");
    expect(toRedovisare12("556012-5790", "aktiebolag")).toBe("165560125790");
  });

  it("prefixes the century for enskild firma", () => {
    // 80 is above the current two-digit year, so it belongs to the 1900s.
    expect(toRedovisare12(EF_10, "enskild_firma")).toBe("198001011231");
  });

  it("passes an already 12-digit value through untouched", () => {
    expect(toRedovisare12("165560125790", "aktiebolag")).toBe("165560125790");
  });

  it("accepts spaces, which the previous hyphen-only strip did not", () => {
    expect(toRedovisare12("556012 5790", "aktiebolag")).toBe("165560125790");
  });

  it("throws on a length it cannot interpret", () => {
    expect(() => toRedovisare12("55601", "aktiebolag")).toThrow(
      /Ogiltigt organisationsnummer/,
    );
  });

  it("stays permissive about the check digit", () => {
    // Export-time conversion must not start rejecting numbers that are already
    // stored and filing: a failed export at a deadline is worse than letting
    // Skatteverket reject it with its own message. See the module docblock.
    expect(toRedovisare12("5560125791", "aktiebolag")).toBe("165560125791");
  });

  it("prefixes 16 for an ideell förening like every other juridisk person", () => {
    // 8-series org numbers are issued by Skatteverket to föreningar; they
    // must never be read as a personnummer century.
    expect(toRedovisare12("814433-4458", "ideell_forening")).toBe(
      "168144334458",
    );
  });
});
