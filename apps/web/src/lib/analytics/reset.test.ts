import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const ph = vi.hoisted(() => ({
  init: vi.fn(),
  identify: vi.fn(),
  reset: vi.fn(),
}));

vi.mock("posthog-js", () => ({ default: ph }));

/** A fresh module graph per test: client.ts keeps the "started" flag per tab. */
async function load() {
  vi.resetModules();
  const client = await import("./client");
  const reset = await import("./reset");
  return { ...client, ...reset };
}

describe("resetAnalyticsIdentity", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubGlobal("window", { location: { pathname: "/" } });
    vi.stubEnv("FORTKNOX_SELF_HOSTED", "false");
    vi.stubEnv("FORTKNOX_POSTHOG_PROJECT_TOKEN", "phc_test");
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.unstubAllEnvs();
  });

  it("resets the SDK at once when it has loaded", async () => {
    const { initAnalytics, analyticsReady, resetAnalyticsIdentity } =
      await load();
    initAnalytics();
    await analyticsReady();

    resetAnalyticsIdentity();

    expect(ph.reset).toHaveBeenCalledTimes(1);
  });

  // identify.test.ts at the pin: a logout while the SDK loads resets after the queued identify, not before.
  it("queues behind analyticsReady while the SDK loads, after the work queued before it", async () => {
    const { initAnalytics, analyticsReady, resetAnalyticsIdentity } =
      await load();
    initAnalytics();
    void analyticsReady().then((posthog) => posthog?.identify("user-1"));

    resetAnalyticsIdentity();
    expect(ph.reset).not.toHaveBeenCalled();
    await analyticsReady();
    await Promise.resolve();

    expect(ph.identify).toHaveBeenCalledTimes(1);
    expect(ph.reset).toHaveBeenCalledTimes(1);
    expect(ph.identify.mock.invocationCallOrder[0]).toBeLessThan(
      ph.reset.mock.invocationCallOrder[0],
    );
  });

  it("does nothing when analytics never started in this tab", async () => {
    const { resetAnalyticsIdentity } = await load();
    resetAnalyticsIdentity();
    await Promise.resolve();
    expect(ph.reset).not.toHaveBeenCalled();
  });

  it("swallows an SDK that throws in reset: the logout flow goes on", async () => {
    const { initAnalytics, analyticsReady, resetAnalyticsIdentity } =
      await load();
    initAnalytics();
    await analyticsReady();
    ph.reset.mockImplementationOnce(() => {
      throw new Error("sdk");
    });
    expect(() => resetAnalyticsIdentity()).not.toThrow();
  });
});
