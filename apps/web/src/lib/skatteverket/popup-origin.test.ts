// Accounted's src/lib/skatteverket/__tests__/popup-origin.test.ts.
import { afterEach, describe, expect, it, vi } from "vitest";
import { isAllowedSkvPopupOrigin } from "./popup-origin";

const APP = "https://app.fortknox.example";
const OAUTH = "https://oauth.fortknox.example";

describe("isAllowedSkvPopupOrigin", () => {
  afterEach(() => {
    vi.unstubAllEnvs();
  });

  it("always allows the window own origin", () => {
    expect(isAllowedSkvPopupOrigin(APP, APP)).toBe(true);
  });

  it("allows the pinned SKV OAuth origin when configured", () => {
    vi.stubEnv("FORTKNOX_SKV_OAUTH_BASE_URL", OAUTH);
    expect(isAllowedSkvPopupOrigin(OAUTH, APP)).toBe(true);
  });

  it("normalises the pinned base URL to an origin (path/trailing slash ignored)", () => {
    vi.stubEnv("FORTKNOX_SKV_OAUTH_BASE_URL", `${OAUTH}/`);
    expect(isAllowedSkvPopupOrigin(OAUTH, APP)).toBe(true);
  });

  it("rejects foreign origins even when a pin is configured", () => {
    vi.stubEnv("FORTKNOX_SKV_OAUTH_BASE_URL", OAUTH);
    expect(isAllowedSkvPopupOrigin("https://evil.example", APP)).toBe(false);
  });

  it("rejects cross-origin messages when no pin is configured", () => {
    vi.stubEnv("FORTKNOX_SKV_OAUTH_BASE_URL", "");
    expect(isAllowedSkvPopupOrigin(OAUTH, APP)).toBe(false);
  });

  it("rejects cross-origin messages when the pin is malformed", () => {
    vi.stubEnv("FORTKNOX_SKV_OAUTH_BASE_URL", "not a url");
    expect(isAllowedSkvPopupOrigin(OAUTH, APP)).toBe(false);
  });
});
