import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { followBackupHop } from "./oauth-hop";

const ROOT = "/extensions/ext/cloud-backup/oauth";

async function hop(
  path: string,
  search: string,
  answer: () => Response,
  token: string | null = "token",
) {
  const calls: [string, RequestInit][] = [];
  const navigate = vi.fn();
  await followBackupHop(path, search, {
    getAccessToken: token ? async () => token : null,
    fetch: (async (url: string, init: RequestInit) => {
      calls.push([url, init]);
      return answer();
    }) as typeof fetch,
    navigate,
  });
  expect(navigate).toHaveBeenCalledOnce();
  return { call: calls[0], went: navigate.mock.calls[0]?.[0] as string };
}

beforeEach(() => {
  vi.spyOn(console, "error").mockImplementation(() => {});
});
afterEach(() => vi.restoreAllMocks());

describe("followBackupHop", () => {
  it("asks the API route of the same path with the session and goes where it says", async () => {
    const { call, went } = await hop(
      `${ROOT}/complete`,
      "?code=c&state=s&provider=dropbox",
      () => Response.json({ redirect: "https://byra.example.se/settings" }),
    );
    expect(call?.[0]).toMatch(
      /\/extensions\/ext\/cloud-backup\/oauth\/complete\?code=c&state=s&provider=dropbox$/,
    );
    expect(call?.[1].headers).toMatchObject({
      Accept: "application/json",
      Authorization: "Bearer token",
    });
    expect(went).toBe("https://byra.example.se/settings");
  });

  it("needs no session on the registered callback", async () => {
    const { call, went } = await hop(
      `${ROOT}/callback`,
      "?code=c&state=s",
      () => Response.json({ redirect: "https://byra.example.se/complete" }),
      null,
    );
    expect(call?.[1].headers).not.toHaveProperty("Authorization");
    expect(went).toBe("https://byra.example.se/complete");
  });

  it.each([
    [`${ROOT}/callback`, "?code=c", "google_drive"],
    [`${ROOT}/dropbox/callback`, "?code=c", "dropbox"],
    [`${ROOT}/complete`, "?code=c&provider=dropbox", "dropbox"],
  ])(
    "lands on the settings page with the failure: %s%s",
    async (path, search, provider) => {
      const landing = `/settings/backup?cloud_backup=error&provider=${provider}&reason=exchange_failed`;
      const refused = () =>
        Response.json({ redirect: "/elsewhere" }, { status: 401 });
      expect((await hop(path, search, refused)).went).toBe(landing);
      expect((await hop(path, search, () => Response.json({}))).went).toBe(
        landing,
      );
    },
  );
});
