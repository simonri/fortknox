import { describe, expect, it } from "vitest";
import { ONBOARDING_STEP_EVENT } from "@/lib/onboarding/step-event";

/**
 * Pins the owner-value stub ONBOARDING_STEP_EVENT to the event name Accounted's src/lib/onboarding/step-event.ts
 * spells (RULINGS ruling 1). The onboarding module replaces the stub file with the port and keeps the value.
 */
describe("owner-value stub: onboarding step event", () => {
  it("ONBOARDING_STEP_EVENT is the funnel's event name", () => {
    expect(ONBOARDING_STEP_EVENT).toBe("onboarding_step_viewed");
  });
});
