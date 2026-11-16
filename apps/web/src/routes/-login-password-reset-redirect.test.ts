import { readFileSync } from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

// Port of Accounted's src/app/(auth)/login/__tests__/password-reset-redirect.test.ts, against the ported login route
// (biome's double quotes; the route's Fortknox path through apiUrl).
const SOURCE = readFileSync(path.resolve(__dirname, "login.tsx"), "utf8");

describe("password reset redirect wiring", () => {
  it("requests the reset through the server route, never with a browser-built callback", () => {
    // POST /auth/password-reset resolves the recovery callback against
    // the brands table from the request host. The browser must not call
    // the identity provider directly with a redirectTo of its own: that is
    // what needed a compiled-in domain list and a redeploy per brand.
    expect(SOURCE).toContain('fetch(apiUrl("/auth/password-reset")');
    expect(SOURCE).not.toContain("resetPasswordForEmail(");
    expect(SOURCE).not.toContain("/auth/callback?next=/reset-password");
  });
});
