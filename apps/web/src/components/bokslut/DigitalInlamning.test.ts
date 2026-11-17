import { describe, expect, it } from "vitest";
import { INLAMNING_COMING_SOON } from "./DigitalInlamning";

/**
 * Pins the owner-value stub INLAMNING_COMING_SOON to what Accounted's src/components/bokslut/DigitalInlamning.tsx
 * computes with NEXT_PUBLIC_BOLAGSVERKET_FILING_ENABLED unset (RULINGS ruling 1): connected filing is not released,
 * so the Bolagsverket parts show as coming soon. The closing module replaces the stub with its port.
 */
describe("owner-value stub: DigitalInlamning", () => {
  it("INLAMNING_COMING_SOON is on while connected filing is unreleased", () => {
    expect(INLAMNING_COMING_SOON).toBe(true);
  });
});
