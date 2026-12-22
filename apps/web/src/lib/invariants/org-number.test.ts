import { describe, expect, it } from "vitest";
import { isLegalPersonOrgNumber, swedishNumberKind } from "./org-number";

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
