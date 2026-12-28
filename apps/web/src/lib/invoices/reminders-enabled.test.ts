import { afterEach, describe, expect, it, vi } from "vitest";

const load = async (value: string | undefined) => {
  vi.resetModules();
  vi.stubEnv("FORTKNOX_REMINDERS_SENDING_ENABLED", value);
  return import("./reminders-enabled");
};

afterEach(() => {
  vi.unstubAllEnvs();
});

describe("remindersActiveFor", () => {
  it.each([undefined, "", "1", "TRUE"])(
    "is false for every company while the product-wide switch is %j",
    async (value) => {
      const { REMINDERS_SENDING_ENABLED, remindersActiveFor } =
        await load(value);
      expect(REMINDERS_SENDING_ENABLED).toBe(false);
      for (const setting of [true, false, null, undefined])
        expect(remindersActiveFor(setting)).toBe(false);
    },
  );

  it("follows the company toggle once sending is on, a missing value counting as off", async () => {
    const { REMINDERS_SENDING_ENABLED, remindersActiveFor } =
      await load("true");
    expect(REMINDERS_SENDING_ENABLED).toBe(true);
    expect(remindersActiveFor(true)).toBe(true);
    for (const setting of [false, null, undefined])
      expect(remindersActiveFor(setting)).toBe(false);
  });
});
