// Accounted's src/lib/auth/__tests__/turnstile.test.ts, the "Turnstile rollout state" cases. The three
// "integration contract" cases read the login/register/sandbox pages, the Docker files and the message catalogues;
// they land with auth.web.01, which ports those.
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  captchaTokenOptions,
  getTurnstileRolloutState,
  isTurnstileSubmissionBlocked,
  resolveTurnstileSiteKey,
} from "./turnstile";

afterEach(() => {
  vi.unstubAllEnvs();
});

describe("Turnstile rollout state", () => {
  it("keeps Auth available while the public site key is absent", () => {
    expect(resolveTurnstileSiteKey(undefined)).toBeNull();
    expect(resolveTurnstileSiteKey("")).toBeNull();
    expect(resolveTurnstileSiteKey("   ")).toBeNull();
    expect(getTurnstileRolloutState(undefined)).toBe("disabled");
    expect(isTurnstileSubmissionBlocked(null, undefined)).toBe(false);
  });

  it("treats an unsubstituted Docker sentinel as disabled", () => {
    for (const sentinel of [
      "__NEXT_PUBLIC_TURNSTILE_SITE_KEY__",
      "__FORTKNOX_TURNSTILE_SITE_KEY__",
    ]) {
      expect(resolveTurnstileSiteKey(sentinel)).toBeNull();
      expect(getTurnstileRolloutState(sentinel)).toBe("disabled");
      expect(isTurnstileSubmissionBlocked(null, sentinel)).toBe(false);
    }
  });

  it("fails closed after the client site key is configured", () => {
    const siteKey = "  public-site-key  ";
    expect(resolveTurnstileSiteKey(siteKey)).toBe("public-site-key");
    expect(getTurnstileRolloutState(siteKey)).toBe("client-enabled");
    expect(isTurnstileSubmissionBlocked(null, siteKey)).toBe(true);
    expect(isTurnstileSubmissionBlocked("", siteKey)).toBe(true);
    expect(isTurnstileSubmissionBlocked("verified-token", siteKey)).toBe(false);
  });

  it("reads the runtime-substituted environment value at call time", () => {
    vi.stubEnv("FORTKNOX_TURNSTILE_SITE_KEY", "");
    expect(getTurnstileRolloutState()).toBe("disabled");

    vi.stubEnv("FORTKNOX_TURNSTILE_SITE_KEY", "runtime-site-key");
    expect(getTurnstileRolloutState()).toBe("client-enabled");
  });

  it("forwards only a non-empty token to the auth API", () => {
    expect(captchaTokenOptions(null)).toEqual({});
    expect(captchaTokenOptions(undefined)).toEqual({});
    expect(captchaTokenOptions("   ")).toEqual({});
    expect(captchaTokenOptions("  token-value  ")).toEqual({
      captchaToken: "token-value",
    });
  });
});
