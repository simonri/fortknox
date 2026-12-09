// Accounted's src/lib/auth/__tests__/turnstile.test.ts. The "integration contract" cases read the ported login and
// register routes (auth.web.01), the deployment files and the message catalogues. The sandbox page's half of the
// first case waits for the sandbox page's port (FOLLOWUPS), so it is its own skipped case.
import { readFileSync } from "node:fs";
import path from "node:path";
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

// Accounted's assertions with Fortknox's names: the reset and signup flows call POST /auth/password-reset and
// POST /auth/signup, the API verifies the token (api.auth.turnstile), the site key is FORTKNOX_TURNSTILE_SITE_KEY and
// the CSP is platform's api.common.security.csp.
const WEB = path.resolve(__dirname, "../../..");
const REPO = path.resolve(WEB, "../..");
const readWebFile = (file: string) =>
  readFileSync(path.join(WEB, file), "utf8");
const readRepoFile = (file: string) =>
  readFileSync(path.join(REPO, file), "utf8");

describe("Turnstile integration contract", () => {
  it("protects every public Supabase Auth flow in scope", () => {
    const login = readWebFile("src/routes/login.tsx");
    const register = readWebFile("src/routes/register.tsx");

    // The password itself goes to Auth0 Universal Login (PLAN 4.4), which runs its own bot detection, so the login
    // page has no password form to protect: Accounted's captchaTokenOptions(passwordCaptchaToken) and
    // action="accounted_login" markers have no counterpart (DECISIONS 2026-11-16 auth.web.01), nor do the
    // f55bc8614 ones of its server-side password sign-in (session-client.ts -> POST /api/auth/login).
    expect(login).toMatch(/auth\.login\(\{\s*loginHint/);
    expect(login).toMatch(
      /\/auth\/password-reset[\s\S]*?captchaTokenOptions\(resetCaptchaToken\)/,
    );
    const authRoutes = readRepoFile("services/api/src/api/auth/signup.py");
    expect(authRoutes).toMatch(/verify_turnstile\(body\.captchaToken/);
    expect(login).toContain('action="accounted_password_reset"');

    expect(register).toMatch(
      /\/auth\/signup[\s\S]*?captchaTokenOptions\(captchaToken\)/,
    );
    expect(register).toContain('action="accounted_signup"');
  });

  // The sandbox page is not ported yet (FOLLOWUPS: its port un-skips this half of Accounted's case). At f55bc8614
  // the anonymous sign-in moved server-side (page -> POST /api/auth/anonymous -> signInAnonymously), so the port
  // carries the token through the API route as well.
  it.skip("protects the sandbox signup flow", () => {
    const sandbox = readWebFile("src/routes/sandbox.tsx");
    expect(sandbox).toMatch(/captchaTokenOptions\(captchaToken\)/);
    expect(sandbox).toContain('action="accounted_sandbox"');
    const anonymousRoute = readRepoFile("services/api/src/api/auth/signup.py");
    expect(anonymousRoute).toMatch(/\/auth\/anonymous[\s\S]*?verify_turnstile/);
  });

  it("keeps the public key, CSP, and Docker runtime contract in sync", () => {
    const envExample = readWebFile(".env.example");
    const csp = readRepoFile("services/api/src/api/common/security/csp.py");

    expect(envExample).toContain("FORTKNOX_TURNSTILE_SITE_KEY=");
    expect(csp).toContain("https://challenges.cloudflare.com");
    expect(csp).toMatch(/script-src[\s\S]*?turnstile/i);
    expect(csp).toMatch(/frame-src[\s\S]*?turnstile/i);
    expect(envExample).not.toContain("TURNSTILE_SECRET_KEY");
  });

  it("ships matching Swedish and English challenge messages", () => {
    const swedish = JSON.parse(readWebFile("src/messages/sv.json")).auth;
    const english = JSON.parse(readWebFile("src/messages/en.json")).auth;
    const keys = [
      "turnstile_checking",
      "turnstile_required",
      "turnstile_error",
    ];

    for (const key of keys) {
      expect(swedish[key]).toBeTypeOf("string");
      expect(swedish[key]).not.toBe("");
      expect(english[key]).toBeTypeOf("string");
      expect(english[key]).not.toBe("");
    }
  });
});
