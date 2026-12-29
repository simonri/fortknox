import { afterEach, describe, expect, it, vi } from "vitest";
import { followMailHop } from "./oauth-hop";

const PATH = "/extensions/ext/mail/oauth/callback";

async function hop(answer: Response) {
  const navigate = vi.fn();
  const fetched = vi.fn(async () => answer);
  await followMailHop(PATH, "?code=c&state=s", {
    getAccessToken: async () => "token",
    fetch: fetched as unknown as typeof fetch,
    navigate,
  });
  return { fetched, navigate };
}

afterEach(() => vi.restoreAllMocks());

describe("followMailHop", () => {
  it("asks the callback route with the session and goes where it says", async () => {
    const { fetched, navigate } = await hop(
      Response.json({
        redirect: "https://books.partner.example/settings/mail",
      }),
    );
    expect(fetched).toHaveBeenCalledWith(
      expect.stringMatching(/\/ext\/mail\/oauth\/callback\?code=c&state=s$/),
      expect.objectContaining({
        headers: { Accept: "application/json", Authorization: "Bearer token" },
      }),
    );
    expect(navigate).toHaveBeenCalledWith(
      "https://books.partner.example/settings/mail",
    );
  });

  it("lands on the mailbox settings with the failure when the route does not answer", async () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    const { navigate } = await hop(new Response(null, { status: 500 }));
    expect(navigate).toHaveBeenCalledWith("/settings/mail?mail=failed");
  });
});
