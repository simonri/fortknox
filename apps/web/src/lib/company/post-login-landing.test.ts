// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { resolvePostLoginDestination } from "./post-login-landing";

/**
 * Fortknox-only cases (Accounted had no test for post-login-landing.ts): only '/clients' passes the whitelist, every
 * failure lands on '/', and the brand host the app is served on goes to GET /clients/landing as ?host=.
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
