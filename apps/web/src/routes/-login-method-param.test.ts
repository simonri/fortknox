import { readFileSync } from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

/**
 * Port of Accounted's src/app/(auth)/login/__tests__/login-method-param.test.ts and bankid-landing.test.ts, against
 * the ported login route (biome's double quotes). Issue #209: "Logga in" from the signup page's "an account with this
 * e-mail already exists" landed on BankID, which then said no account was linked to it. The panel choice lives in
 * lib/auth/login-method.ts (unit-tested there); these assert that the page uses it, on the page source.
 */
const SOURCE = readFileSync(path.resolve(__dirname, "login.tsx"), "utf8");

const CODE = SOURCE.split("\n")
  .filter((line) => !/^\s*(\*|\/\/|\/\*)/.test(line))
  .join("\n");

/** CODE with every whitespace run collapsed to one space, for statements biome wraps. */
const FLAT = CODE.replace(/\s+/g, " ");

function between(startMarker: string, endMarker: string): string {
  const start = CODE.indexOf(startMarker);
  expect(start, startMarker).toBeGreaterThan(-1);
  const end = CODE.indexOf(endMarker, start);
  expect(end, endMarker).toBeGreaterThan(start);
  return CODE.slice(start, end);
}

describe("the method parameter on /login", () => {
  it("chooses the first panel through the shared resolver, for a plain visit too", () => {
    expect(FLAT).toContain(
      "const requestedMethod = loginMethodFromParam( searchParams.get(LOGIN_METHOD_PARAM), )",
    );
    const initial = between(
      "const [method, setMethod] = useState<LoginMethod>(",
      "const prevMethodRef",
    );
    expect(initial).toContain("resolveInitialLoginMethod({");
    expect(initial).toContain("requested: requestedMethod");
    expect(initial).toContain("remembered: initialMethod");
    expect(initial).toContain("timedOut: timeoutReason !== null");
    expect(initial).toContain("passwordLoginEnabled");
  });

  it("is read in one place and feeds nothing but the panel choice", () => {
    expect(CODE.match(/searchParams\.get\(LOGIN_METHOD_PARAM\)/g)).toHaveLength(
      1,
    );
    expect(CODE).not.toContain('searchParams.get("method")');
    expect(CODE.match(/requestedMethod/g)).toHaveLength(2);
  });
});

describe("the address the signup page hands over", () => {
  it("is taken from the tab once and only filled in", () => {
    const effect = between(
      "const handedOff = takeLoginEmailHandoff()",
      "}, [])",
    );
    expect(effect).toContain("setEmail((current) => current || handedOff)");
    // A prefill, never a sign-in: nothing in the effect submits or signs in.
    expect(effect).not.toMatch(
      /requestSubmit|\.submit\(|auth\.login|handleEmailLogin/,
    );
  });

  it("never comes from the URL", () => {
    expect(CODE).not.toMatch(/searchParams\.get\("email"\)/);
  });
});

describe("BankID finds no account (the reverse case)", () => {
  it('opens the e-mail form under the "Logga in med e-post nedan" message', () => {
    const branch = between('if (result.error === "no_account") {', "return");
    expect(branch).toContain("setBankIdNoAccount(");
    expect(branch).toContain('setMethod("email")');
  });
});

describe("BankID login landing (crm#1034)", () => {
  // The first case of bankid-landing.test.ts (the completion handler pushes resolvePostLoginDestination()) has no
  // counterpart yet: a completed BankID login becomes an Auth0 session through the PLAN 9 exchange (FOLLOWUPS
  // auth.web.02) and then lands through /auth/callback, whose landing is the API's.
  it("never routes a sign-in to the company picker", () => {
    // The picker used to be the hardwired BankID landing, so a user whose
    // BankID lists a company they never added met it at every login.
    expect(SOURCE).not.toMatch(/navigate\([^)]*select-company/);
    expect(SOURCE).not.toMatch(/router\.(push|replace)\([^)]*select-company/);
    expect(SOURCE).not.toMatch(
      /location\.(assign|replace)\([^)]*select-company/,
    );
    expect(SOURCE).not.toMatch(/location\.href\s*=\s*[^;\n]*select-company/);
  });
});
