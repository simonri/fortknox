import { describe, expect, it } from "vitest";
import { phoneToE164 } from "./identifiers";

// The phoneToE164 case of Accounted's src/lib/digital-mailboxes/__tests__/identifiers-and-tokens.test.ts, pinning the
// web stub; the owner (channels.api.06) ports the whole suite.
describe("phoneToE164 (web stub)", () => {
  it("normalises Swedish mobile numbers to E.164", () => {
    expect(phoneToE164("070-123 45 67")).toBe("+46701234567");
    expect(phoneToE164("+46 70 123 45 67")).toBe("+46701234567");
    expect(phoneToE164("0046701234567")).toBe("+46701234567");
    expect(phoneToE164("46701234567")).toBe("+46701234567");
    expect(phoneToE164("12")).toBeNull();
    expect(phoneToE164("")).toBeNull();
  });
});
