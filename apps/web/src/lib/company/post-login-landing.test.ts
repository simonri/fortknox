// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { resolvePostLoginDestination } from "./post-login-landing";

/**
 * The pin's src/lib/company/__tests__/post-login-landing.test.ts (3 cases), then the Fortknox-only cases written
 * before Accounted had a test: only the whitelisted destinations pass, every failure lands on '/', and the brand host
 * the app is served on goes to GET /clients/landing as ?host=.
 *
 * 'follows the cockpit and every start page' is skipped until tenancy.delta.07 brings post-login-landing.ts to the
 * pin (isStartPagePath over lib/company/start-page.ts, tenancy.api.06): the whitelist is '/clients' and '/' alone
 * until then.
 */

let answer: () => Promise<Response> = async () => new Response("{}");
const requested: URL[] = [];

beforeEach(() => {
  requested.length = 0;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      requested.push(
        new URL(input instanceof Request ? input.url : String(input)),
      );
      return answer();
    }),
  );
});

afterEach(() => {
  vi.unstubAllGlobals();
});

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

describe("resolvePostLoginDestination at the pin", () => {
  it.skip("follows the cockpit and every start page", async () => {
    for (const destination of [
      "/clients",
      "/",
      "/bookkeeping",
      "/att-bokfora",
      "/supplier-invoices",
      "/invoices",
      "/reports/resultatrapport",
    ]) {
      answer = async () => json({ data: { destination } });
      expect(await resolvePostLoginDestination()).toBe(destination);
    }
  });

  it("lands on / for anything else the answer names", async () => {
    for (const destination of [
      "https://evil.example/",
      "//evil.example",
      "/settings/api",
      null,
      3,
    ]) {
      answer = async () => json({ data: { destination } });
      expect(await resolvePostLoginDestination()).toBe("/");
    }
  });

  it("lands on / when the question fails", async () => {
    answer = async () => json({ error: "x" }, 500);
    expect(await resolvePostLoginDestination()).toBe("/");
    answer = async () => {
      throw new TypeError("offline");
    };
    expect(await resolvePostLoginDestination()).toBe("/");
    answer = async () => new Response("<html>", { status: 200 });
    expect(await resolvePostLoginDestination()).toBe("/");
  });
});

describe("resolvePostLoginDestination", () => {
  it("returns /clients when the server says so, asking with the app's host", async () => {
    answer = async () => json({ data: { destination: "/clients" } });
    expect(await resolvePostLoginDestination()).toBe("/clients");
    expect(requested).toHaveLength(1);
    expect(requested[0]?.pathname).toBe("/clients/landing");
    expect(requested[0]?.searchParams.get("host")).toBe(window.location.host);
  });

  it("returns / for '/'", async () => {
    answer = async () => json({ data: { destination: "/" } });
    expect(await resolvePostLoginDestination()).toBe("/");
  });

  it("never follows a destination outside the whitelist", async () => {
    answer = async () =>
      json({ data: { destination: "https://evil.example/" } });
    expect(await resolvePostLoginDestination()).toBe("/");
  });

  it("returns / on a non-ok response", async () => {
    answer = async () => json({ data: { destination: "/clients" } }, 401);
    expect(await resolvePostLoginDestination()).toBe("/");
  });

  it("returns / when the request fails", async () => {
    answer = async () => {
      throw new TypeError("Failed to fetch");
    };
    expect(await resolvePostLoginDestination()).toBe("/");
  });

  it("returns / for a payload without data or a body that is not JSON", async () => {
    answer = async () => json({});
    expect(await resolvePostLoginDestination()).toBe("/");
    answer = async () => new Response("<html>", { status: 200 });
    expect(await resolvePostLoginDestination()).toBe("/");
  });
});
