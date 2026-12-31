import { describe, expect, it } from "vitest";
import { phoneToE164 } from "./identifiers";

// The phoneToE164 case of Accounted's src/lib/digital-mailboxes/__tests__/identifiers-and-tokens.test.ts, for the
// web copy; the whole suite is services/api/src/api/tests/channels/test_digital_mailbox_identifiers.py.
describe("phoneToE164", () => {
  it("normalises Swedish mobile numbers to E.164", () => {
    expect(phoneToE164("070-123 45 67")).toBe("+46701234567");
    expect(phoneToE164("+46 70 123 45 67")).toBe("+46701234567");
    expect(phoneToE164("0046701234567")).toBe("+46701234567");
    expect(phoneToE164("46701234567")).toBe("+46701234567");
    expect(phoneToE164("12")).toBeNull();
    expect(phoneToE164("")).toBeNull();
  });
});
