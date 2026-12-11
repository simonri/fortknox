// The SecuritySettings reads and unenrolment (tenancy.web.05's stubs, closed by auth.api.05) over session-client.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  AAL2_REQUIRED_TO_UNENROLL,
  fetchOwnSecurityStatus,
  unenrollOwnMfaFactor,
} from "./mfa-factors";

vi.mock("@/lib/extensions/api-fetch", () => ({
  apiFetch: (path: string, init: RequestInit) =>
    globalThis.fetch(`https://api.test${path}`, init),
}));

let fetchMock: ReturnType<typeof vi.fn>;

function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

beforeEach(() => {
  fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("fetchOwnSecurityStatus", () => {
  it("reads the TOTP factors and the user's app_metadata", async () => {
    fetchMock.mockImplementation(async (url: string) =>
      url.endsWith("/auth/mfa")
        ? json(200, {
            data: {
              factors: [
                {
                  id: "t1",
                  factor_type: "totp",
                  status: "verified",
                  friendly_name: null,
                },
                {
                  id: "w1",
                  factor_type: "webauthn",
                  status: "verified",
                  friendly_name: "Nyckel",
                },
                {
                  id: "t2",
                  factor_type: "totp",
                  status: "unverified",
                  friendly_name: null,
                },
              ],
              currentLevel: "aal2",
              nextLevel: "aal2",
            },
          })
        : json(200, {
            data: { id: "u1", app_metadata: { has_password: true } },
          }),
    );

    await expect(fetchOwnSecurityStatus()).resolves.toEqual({
      factors: {
        totp: [
          { id: "t1", status: "verified" },
          { id: "t2", status: "unverified" },
        ],
      },
      user: { app_metadata: { has_password: true } },
    });
  });

  it("resolves null for a read that failed, as each read's error result did", async () => {
    fetchMock.mockResolvedValue(
      json(401, { error: { code: "unauthorized", message: "x" } }),
    );
    await expect(fetchOwnSecurityStatus()).resolves.toEqual({
      factors: null,
      user: null,
    });
  });
});

describe("unenrollOwnMfaFactor", () => {
  it("removes the factor, and words a refusal below AAL2 as GoTrue did so the page steps up", async () => {
    fetchMock.mockResolvedValueOnce(json(200, { data: { unenrolled: true } }));
    await expect(unenrollOwnMfaFactor("t1")).resolves.toEqual({ error: null });
    expect(fetchMock.mock.calls[0][0]).toBe(
      "https://api.test/auth/mfa/unenroll",
    );

    fetchMock.mockResolvedValueOnce(
      json(403, {
        error: {
          code: "insufficient_aal",
          message: "Verifiera med tvåstegsverifiering först.",
        },
      }),
    );
    await expect(unenrollOwnMfaFactor("t1")).resolves.toEqual({
      error: { message: AAL2_REQUIRED_TO_UNENROLL },
    });

    fetchMock.mockResolvedValueOnce(
      json(404, {
        error: { code: "mfa_factor_not_found", message: "Hittades inte." },
      }),
    );
    await expect(unenrollOwnMfaFactor("t9")).resolves.toEqual({
      error: { message: "Hittades inte." },
    });
  });
});
