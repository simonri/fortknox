import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";

/**
 * /robots.txt: disallow the signed-in app and every token link, allow only
 * the anonymous agent-discovery surfaces llms.txt points at.
 *
 * Fortknox: Accounted's src/app/__tests__/robots.test.ts. Accounted's app/robots.ts returned the rules and Next
 * rendered them; the SPA serves the rendered file as it is from public/robots.txt, so the first case pins its bytes
 * (Next's resolveRobots output). The allow/deny cases read the file with the RFC 9309 rules Accounted's parser
 * applied (lib/vendor-logos/robots.ts, parties' and server-side in Fortknox): the `*` group, longest match wins,
 * Allow on a tie. The file has no `*` or `$` in a pattern, so a prefix match is the whole matcher here.
 */
const served = readFileSync(
  new URL("../../public/robots.txt", import.meta.url),
  "utf8",
);

/** Whether a generic crawler may fetch `path`: the product token names no group in the file, so `*` applies. */
function allowedByRobots(text: string, path: string): boolean {
  const rules: Array<{ allow: boolean; pattern: string }> = [];
  let inStarGroup = false;
  for (const raw of text.split(/\r?\n|\r/)) {
    const line = raw.replace(/#[\s\S]*$/, "").trim();
    const colon = line.indexOf(":");
    if (colon < 0) continue;
    const field = line.slice(0, colon).trim().toLowerCase();
    const value = line.slice(colon + 1).trim();
    if (field === "user-agent") inStarGroup = value === "*";
    else if (inStarGroup && (field === "allow" || field === "disallow")) {
      if (field === "disallow" && value === "") continue;
      rules.push({ allow: field === "allow", pattern: value });
    }
  }
  let best: { allow: boolean; pattern: string } | null = null;
  for (const rule of rules) {
    if (!path.startsWith(rule.pattern)) continue;
    if (
      !best ||
      rule.pattern.length > best.pattern.length ||
      (rule.pattern.length === best.pattern.length && rule.allow)
    )
      best = rule;
  }
  return best ? best.allow : true;
}

describe("robots.txt", () => {
  it("is one group for every crawler: the discovery surfaces, then Disallow: /", () => {
    expect(served).toBe(
      [
        "User-Agent: *",
        "Allow: /llms.txt",
        "Allow: /llms-full.txt",
        "Allow: /docs",
        "Allow: /api/v1/openapi.json",
        "Allow: /.well-known/",
        "Disallow: /",
        "",
        "",
      ].join("\n"),
    );
  });

  it("advertises no sitemap and no host", () => {
    expect(served).not.toMatch(/^(Sitemap|Host):/m);
  });

  it.each([
    "/llms.txt",
    "/llms-full.txt",
    "/docs/api",
    "/docs/api.md",
    "/api/v1/openapi.json",
    "/.well-known/skills/index.json",
    "/.well-known/oauth-authorization-server",
  ])("lets crawlers fetch the discovery surface %s", (path) => {
    expect(allowedByRobots(served, path)).toBe(true);
  });

  it.each([
    "/",
    "/login",
    "/register",
    "/invoices",
    "/settings/api",
    "/invite/6f1c2a3e-token",
    "/payslip/6f1c2a3e-token",
    "/koppla/6f1c2a3e-token",
    "/betala/6f1c2a3e-token",
    "/attest/6f1c2a3e-token",
    "/invoice-action/6f1c2a3e-token",
    "/reset-password",
    "/auth/callback",
    "/sandbox",
    "/terms",
    "/api/v1/companies",
    "/api/extensions/ext/mcp-server/mcp",
  ])("keeps crawlers out of %s", (path) => {
    expect(allowedByRobots(served, path)).toBe(false);
  });
});
