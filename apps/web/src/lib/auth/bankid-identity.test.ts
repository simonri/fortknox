// lib/auth/bankid-identity.ts: BankIdSettings' read of the caller's own bankid_identities row.
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fetchOwnBankIdIdentity } from "./bankid-identity";

const apiFetch = vi.fn();
vi.mock("@/lib/extensions/api-fetch", () => ({
  apiFetch: (...args: unknown[]) => apiFetch(...args),
}));

function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), { status });
}

beforeEach(() => {
  apiFetch.mockReset();
});

describe("fetchOwnBankIdIdentity", () => {
  it("returns the linked identity from GET /auth/bankid-identity", async () => {
    const identity = {
      given_name: "Anna",
      surname: "Andersson",
      linked_at: "2026-03-04T05:06:07+00:00",
    };
    apiFetch.mockResolvedValue(json(200, { data: identity }));
    expect(await fetchOwnBankIdIdentity()).toEqual(identity);
    expect(apiFetch.mock.calls[0][0]).toBe("/auth/bankid-identity");
  });

  it("returns null when nothing is linked", async () => {
    apiFetch.mockResolvedValue(json(200, { data: null }));
    expect(await fetchOwnBankIdIdentity()).toBeNull();
  });

  it("returns null on a refusal or a network failure, as the read's error result did", async () => {
    apiFetch.mockResolvedValue(json(401, { error: { code: "unauthorized" } }));
    expect(await fetchOwnBankIdIdentity()).toBeNull();
    apiFetch.mockRejectedValue(new TypeError("offline"));
    expect(await fetchOwnBankIdIdentity()).toBeNull();
  });
});
