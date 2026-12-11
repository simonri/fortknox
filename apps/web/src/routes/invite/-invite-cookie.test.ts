/**
 * Port of Accounted's src/app/invite/[token]/__tests__/invite-cookie.test.ts.
 *
 * The invite cookie is written by routes/invite/$token.tsx before it hands
 * the invitee off to /register or /login. That hop has to survive an email
 * round-trip: the invitee registers at 17:00 and confirms the mail the next
 * morning. The page used to write `max-age=3600` at three separate call sites
 * against a much longer-lived invitation, so the cookie was gone long before
 * the invitee came back and acceptance became impossible with no recovery
 * path.
 *
 * These tests assert on the page source, as Accounted's did. Fortknox: the source is biome-formatted (double quotes,
 * semicolons, wrapped lines), so the matchers read it in that spelling; and the server-side lifetime lives in the API
 * (api.auth.invite_tokens.get_invite_expiry), so the drift guard against it is the pytest
 * services/api/src/api/tests/tenancy/test_invite_cookie_ttl.py, while this file checks the page against
 * INVITE_TTL_HOURS (lib/auth/invite-ttl.ts), the lifetime that test compares with the API's.
 */
import fs from "node:fs";
import path from "node:path";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  consumeInviteCookie,
  INVITE_COOKIE_NAME,
  type InviteAcceptPost,
  isDefinitiveInviteDisposition,
} from "@/lib/auth/consume-invite-cookie";
import { INVITE_TTL_HOURS, INVITE_TTL_SECONDS } from "@/lib/auth/invite-ttl";

const PAGE_PATH = path.resolve(__dirname, "$token.tsx");
const SRC = fs.readFileSync(PAGE_PATH, "utf8");

/**
 * Every line of the page that writes the invite cookie. A write is identified
 * by carrying both a max-age and the samesite attribute, which excludes the
 * delete performed elsewhere (`max-age=0`, no other attributes). Comment lines
 * are dropped so prose describing the flags cannot be mistaken for a write.
 */
function cookieWriteLines(): string[] {
  return SRC.split("\n")
    .filter((line) => !/^\s*(\*|\/\/|\/\*)/.test(line))
    .filter(
      (line) => line.includes("samesite=lax") && line.includes("max-age="),
    );
}

/**
 * Resolve the max-age used by a cookie write. Handles a bare literal
 * (`max-age=3600`) and an interpolated constant (`max-age=${NAME}`), so the
 * assertion survives either spelling instead of only testing today's one.
 */
function resolveMaxAge(writeLine: string): number {
  const raw = writeLine.match(/max-age=([^;`]+)/)?.[1]?.trim();
  if (!raw) throw new Error(`no max-age in invite cookie write: ${writeLine}`);

  const interpolated = raw.match(/^\$\{(\w+)\}$/)?.[1];
  if (!interpolated) return Number(raw);

  return resolveConstant(interpolated);
}

/**
 * The value of a constant the page uses: the shared invitation lifetime it
 * imports, or a local declaration that is a number, a product of numbers, or
 * another such constant.
 */
function resolveConstant(name: string): number {
  if (name === "INVITE_TTL_SECONDS") {
    // Only the real constant counts: a local const of the same name would
    // be a restated number again.
    expect(SRC).toMatch(
      /import \{[^}]*\bINVITE_TTL_SECONDS\b[^}]*\} from "@\/lib\/auth\/invite-ttl"/,
    );
    expect(SRC).not.toMatch(/const INVITE_TTL_SECONDS\b/);
    return INVITE_TTL_SECONDS;
  }

  const decl = SRC.match(new RegExp(`const ${name} = (.+)`))?.[1];
  if (!decl) throw new Error(`${name} is used but never declared`);

  return decl
    .replace(/;\s*$/, "")
    .split("*")
    .map((part) => part.trim())
    .map((part) => (/^\d+$/.test(part) ? Number(part) : resolveConstant(part)))
    .reduce((product, n) => product * n, 1);
}

describe("invite cookie lifetime", () => {
  // The original finding: the page wrote 3600 against a far longer invitation.
  it("lives exactly as long as the invitation it carries", () => {
    const ttl = INVITE_TTL_SECONDS;
    // sanity: the shared lifetime is what the API stamps (the pytest drift guard)
    expect(ttl).toBe(INVITE_TTL_HOURS * 60 * 60);

    const writes = cookieWriteLines();
    expect(writes.length).toBeGreaterThan(0);

    for (const write of writes) {
      expect(resolveMaxAge(write)).toBe(ttl);
    }
  });

  it("survives the overnight gap between registering and confirming the email", () => {
    const OVERNIGHT_SECONDS = 15 * 60 * 60; // 17:00 to 08:00 the next morning

    for (const write of cookieWriteLines()) {
      expect(resolveMaxAge(write)).toBeGreaterThan(OVERNIGHT_SECONDS);
    }
  });

  // Never longer than the server honours: past expires_at the token is dead
  // regardless, and a cookie outliving that is lifetime nobody grants.
  it("never outlives the server-side bound", () => {
    for (const write of cookieWriteLines()) {
      expect(resolveMaxAge(write)).toBeLessThanOrEqual(INVITE_TTL_SECONDS);
    }
  });
});

describe("invite cookie construction", () => {
  // Three separate literals is how the max-age drifts in the first place.
  it("is built in exactly one place", () => {
    expect(cookieWriteLines()).toHaveLength(1);
  });

  // A number restated on the page is how the cookie and the invitation
  // drifted apart before: the lifetime comes from the one constant.
  it("takes its lifetime from the shared invitation lifetime, not a number of its own", () => {
    expect(SRC).toMatch(
      /const INVITE_COOKIE_MAX_AGE_SECONDS = INVITE_TTL_SECONDS\b/,
    );
  });

  it("is still written on all three hops off the invite page", () => {
    const callSites =
      SRC.match(/document\.cookie = buildInviteCookie\(/g) ?? [];
    expect(callSites).toHaveLength(3);
  });

  it("takes the cookie name from the consume-side helper rather than a literal", () => {
    expect(SRC).toContain(
      'import { INVITE_COOKIE_NAME } from "@/lib/auth/consume-invite-cookie"',
    );
    expect(SRC).not.toMatch(/document\.cookie = `gnubok-invite-token=/);
  });
});

describe("invite cookie flags", () => {
  const write = () => cookieWriteLines()[0];

  it("keeps the site-wide path so every auth surface can read it", () => {
    expect(write()).toContain("path=/;");
  });

  it("keeps samesite=lax", () => {
    expect(write()).toContain("samesite=lax");
  });

  it("keeps secure conditional on https and nothing else", () => {
    // The flag is interpolated at the tail of the cookie string, never a
    // hardcoded '; secure' that would break cookie writes on http self-hosts.
    expect(write()).toMatch(/samesite=lax\$\{\w+\}`/);
    // The formatter wraps the ternary: compare with whitespace collapsed.
    expect(SRC.replace(/\s+/g, " ")).toContain(
      'window.location.protocol === "https:" ? "; secure" : ""',
    );
  });

  // Not a regression: the cookie is written from document.cookie, so httponly
  // is impossible by construction. Asserted so a future reader does not think
  // the flag was dropped as part of widening the lifetime.
  it("is not httponly, by construction", () => {
    expect(write()).not.toMatch(/httponly/i);
  });
});

/**
 * The consume side (lib/auth/consume-invite-cookie.ts) retains the cookie on
 * transient failures, which compounds with a max-age as long as the
 * invitation. Re-assert here that the cookie is still destroyed the moment
 * the outcome is definitive, so the two do not add up to a token that lingers
 * after it is spent. Fortknox: the acceptance POST is consumeInviteCookie's injected
 * `post` (the API client) in place of the stubbed global fetch.
 */
describe("the cookie is still cleared on a definitive outcome", () => {
  const TOKEN = "gnubok_inv_Zm9vYmFyLXRva2Vu";

  function installCookieJar(initial: Record<string, string> = {}) {
    const jar = new Map(Object.entries(initial));

    Object.defineProperty(globalThis, "document", {
      configurable: true,
      value: {
        get cookie() {
          return [...jar.entries()].map(([k, v]) => `${k}=${v}`).join("; ");
        },
        set cookie(raw: string) {
          const [pair, ...attrs] = raw.split(";").map((s) => s.trim());
          const eq = pair.indexOf("=");
          const name = pair.slice(0, eq);
          const value = pair.slice(eq + 1);
          if (attrs.some((a) => /^max-age=0$/i.test(a)) || value === "") {
            jar.delete(name);
          } else {
            jar.set(name, value);
          }
        },
      },
    });

    return jar;
  }

  let post: ReturnType<typeof vi.fn<InviteAcceptPost>>;
  let realDocument: PropertyDescriptor | undefined;

  beforeEach(() => {
    vi.clearAllMocks();
    post = vi.fn<InviteAcceptPost>();
    realDocument = Object.getOwnPropertyDescriptor(globalThis, "document");
    vi.spyOn(console, "error").mockImplementation(() => {});
  });

  afterEach(() => {
    if (realDocument)
      Object.defineProperty(globalThis, "document", realDocument);
    else Reflect.deleteProperty(globalThis, "document");
    vi.restoreAllMocks();
  });

  it("clears the cookie once the invite is accepted", async () => {
    const jar = installCookieJar({ [INVITE_COOKIE_NAME]: TOKEN });
    post.mockResolvedValue({ status: 200 });

    const result = await consumeInviteCookie({ post });

    expect(isDefinitiveInviteDisposition(result.disposition!)).toBe(true);
    expect(jar.has(INVITE_COOKIE_NAME)).toBe(false);
  });

  it("clears the cookie once the invitation itself has expired (410)", async () => {
    const jar = installCookieJar({ [INVITE_COOKIE_NAME]: TOKEN });
    post.mockResolvedValue({ status: 410 });

    const result = await consumeInviteCookie({ post });

    expect(result.disposition).toBe("spent");
    expect(jar.has(INVITE_COOKIE_NAME)).toBe(false);
  });

  it("still retains it on a transient failure, now for the full invite window", async () => {
    const jar = installCookieJar({ [INVITE_COOKIE_NAME]: TOKEN });
    post.mockResolvedValue({ status: 500 });

    const result = await consumeInviteCookie({ post });

    expect(result.cleared).toBe(false);
    expect(jar.get(INVITE_COOKIE_NAME)).toBe(TOKEN);
  });
});
