import { afterEach, expect, it, vi } from "vitest";

afterEach(() => {
  vi.unstubAllEnvs();
  vi.resetModules();
});

it.each([
  ["", false],
  ["1", false],
  ["false", false],
  ["true", true],
])(
  "connected filing with FORTKNOX_BOLAGSVERKET_FILING_ENABLED=%s is released: %s",
  async (value, released) => {
    vi.stubEnv("FORTKNOX_BOLAGSVERKET_FILING_ENABLED", value);
    const { CONNECTED_FILING_PUBLIC_RELEASED } = await import("./capabilities");
    expect(CONNECTED_FILING_PUBLIC_RELEASED).toBe(released);
  },
);
