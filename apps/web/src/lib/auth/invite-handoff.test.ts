// Accounted's src/app/(auth)/reset-password/__tests__/invite-handoff.test.ts. The acceptance POST is the injected
// `post` where the TS stubbed the global fetch. The "reset-password page wiring" and "invite problem wording" cases
// read the page and the message catalogues, which auth.web.01 ports: they are written below and skipped until then
// (FOLLOWUPS: auth.web.01 un-skips them and points the path and markers at its page).
import { readFileSync } from "node:fs";
import path from "node:path";
import {
  afterEach,
  beforeEach,
  describe,
  expect,
  it,
  type Mock,
  vi,
} from "vitest";
import {
  INVITE_COOKIE_NAME,
  INVITE_PROBLEM_MESSAGE_KEYS,
  type InviteAcceptPost,
} from "./consume-invite-cookie";
import {
  handoffPendingInvite,
  INVITE_ACCEPTED_DESTINATION,
  INVITE_RETRY_DESTINATION,
  type InviteHandoffDeps,
} from "./invite-handoff";
import { installCookieJar } from "./test-cookie-jar";

const TOKEN = "gnubok_inv_Zm9vYmFyLXRva2Vu";

let postMock: Mock<InviteAcceptPost>;
let reportProblem: Mock<InviteHandoffDeps["reportProblem"]>;
let getUser: Mock<InviteHandoffDeps["getUser"]>;
let getAssuranceLevel: Mock<InviteHandoffDeps["getAssuranceLevel"]>;

/** An ordinary hosted user: no BankID link, no TOTP step-up owed. */
function deps(overrides: Partial<InviteHandoffDeps> = {}): InviteHandoffDeps {
  return {
    getUser,
    getAssuranceLevel,
    reportProblem,
    post: postMock,
    ...overrides,
  };
}

beforeEach(() => {
  vi.clearAllMocks();
  postMock = vi.fn<InviteAcceptPost>();
  vi.spyOn(console, "error").mockImplementation(() => {});
  reportProblem = vi.fn<InviteHandoffDeps["reportProblem"]>();
  getUser = vi
    .fn<InviteHandoffDeps["getUser"]>()
    .mockResolvedValue({ app_metadata: {} });
  getAssuranceLevel = vi
    .fn<InviteHandoffDeps["getAssuranceLevel"]>()
    .mockResolvedValue({ currentLevel: "aal1", nextLevel: "aal1" });
});

afterEach(() => {
  vi.unstubAllEnvs();
  Reflect.deleteProperty(globalThis, "document");
  vi.restoreAllMocks();
});

function respondWith(status: number) {
  postMock.mockResolvedValue({ status });
}

describe("invite handoff after a password reset", () => {
  it("joins the invited company and lands the user in the app", async () => {
    const jar = installCookieJar({ [INVITE_COOKIE_NAME]: TOKEN });
    respondWith(200);

    const destination = await handoffPendingInvite(deps());

    expect(postMock).toHaveBeenCalledWith("/team/accept", { token: TOKEN });
    expect(destination).toBe(INVITE_ACCEPTED_DESTINATION);
    expect(reportProblem).not.toHaveBeenCalled();
    expect(jar.has(INVITE_COOKIE_NAME)).toBe(false);
  });

  it("joins a user who already has a company of their own too", async () => {
    const jar = installCookieJar({ [INVITE_COOKIE_NAME]: TOKEN });
    respondWith(200);

    const destination = await handoffPendingInvite(deps());

    expect(postMock).toHaveBeenCalledTimes(1);
    expect(destination).toBe(INVITE_ACCEPTED_DESTINATION);
    expect(destination).not.toBe("/onboarding");
    expect(jar.has(INVITE_COOKIE_NAME)).toBe(false);
  });

  it("treats already-a-member (409) as joined", async () => {
    const jar = installCookieJar({ [INVITE_COOKIE_NAME]: TOKEN });
    respondWith(409);

    const destination = await handoffPendingInvite(deps());

    expect(destination).toBe(INVITE_ACCEPTED_DESTINATION);
    expect(reportProblem).not.toHaveBeenCalled();
    expect(jar.has(INVITE_COOKIE_NAME)).toBe(false);
  });

  it("retains the token on a transient failure, reports it, and asks for a server-side retry", async () => {
    const jar = installCookieJar({ [INVITE_COOKIE_NAME]: TOKEN });
    respondWith(500);

    const destination = await handoffPendingInvite(deps());

    expect(jar.get(INVITE_COOKIE_NAME)).toBe(TOKEN);
    expect(reportProblem).toHaveBeenCalledWith("retryable");
    expect(destination).toBe(INVITE_RETRY_DESTINATION);
    expect(destination).not.toBe("/onboarding");
  });

  it("retains the token when the request never reaches the server", async () => {
    const jar = installCookieJar({ [INVITE_COOKIE_NAME]: TOKEN });
    postMock.mockRejectedValue(new TypeError("Failed to fetch"));

    const destination = await handoffPendingInvite(deps());

    expect(jar.get(INVITE_COOKIE_NAME)).toBe(TOKEN);
    expect(reportProblem).toHaveBeenCalledWith("retryable");
    expect(destination).toBe(INVITE_RETRY_DESTINATION);
  });

  it("retains the token on an email mismatch (403) without a futile retry", async () => {
    const jar = installCookieJar({ [INVITE_COOKIE_NAME]: TOKEN });
    respondWith(403);

    const destination = await handoffPendingInvite(deps());

    expect(jar.get(INVITE_COOKIE_NAME)).toBe(TOKEN);
    expect(reportProblem).toHaveBeenCalledWith("wrong_email");
    expect(destination).toBeNull();
  });

  it("clears a spent token (410) and reports it", async () => {
    const jar = installCookieJar({ [INVITE_COOKIE_NAME]: TOKEN });
    respondWith(410);

    const destination = await handoffPendingInvite(deps());

    expect(jar.has(INVITE_COOKIE_NAME)).toBe(false);
    expect(reportProblem).toHaveBeenCalledWith("spent");
    expect(destination).toBeNull();
  });

  it("does nothing at all when there is no invite cookie", async () => {
    installCookieJar({ "sb-access-token": "x" });

    const destination = await handoffPendingInvite(deps());

    expect(postMock).not.toHaveBeenCalled();
    expect(getUser).not.toHaveBeenCalled();
    expect(reportProblem).not.toHaveBeenCalled();
    expect(destination).toBeNull();
  });
});

describe("a session that still owes an MFA step-up", () => {
  beforeEach(() => {
    vi.stubEnv("FORTKNOX_SELF_HOSTED", "");
    getAssuranceLevel.mockResolvedValue({
      currentLevel: "aal1",
      nextLevel: "aal2",
    });
  });

  it("defers without touching the token or claiming the wrong address", async () => {
    const jar = installCookieJar({ [INVITE_COOKIE_NAME]: TOKEN });
    respondWith(403);

    const destination = await handoffPendingInvite(deps());

    expect(postMock).not.toHaveBeenCalled();
    expect(reportProblem).not.toHaveBeenCalled();
    expect(jar.get(INVITE_COOKIE_NAME)).toBe(TOKEN);
    expect(destination).toBeNull();
  });

  it("does not defer a BankID-linked user, whom nothing would bounce", async () => {
    const jar = installCookieJar({ [INVITE_COOKIE_NAME]: TOKEN });
    respondWith(200);

    const destination = await handoffPendingInvite(
      deps({
        getUser: async () => ({ app_metadata: { bankid_linked: true } }),
      }),
    );

    expect(postMock).toHaveBeenCalledTimes(1);
    expect(destination).toBe(INVITE_ACCEPTED_DESTINATION);
    expect(jar.has(INVITE_COOKIE_NAME)).toBe(false);
  });

  it("does not defer on self-hosted, where MFA is never enforced", async () => {
    vi.stubEnv("FORTKNOX_SELF_HOSTED", "true");
    installCookieJar({ [INVITE_COOKIE_NAME]: TOKEN });
    respondWith(200);

    const destination = await handoffPendingInvite(deps());

    expect(postMock).toHaveBeenCalledTimes(1);
    expect(destination).toBe(INVITE_ACCEPTED_DESTINATION);
  });

  it("still attempts when the assurance level cannot be read", async () => {
    installCookieJar({ [INVITE_COOKIE_NAME]: TOKEN });
    respondWith(200);

    const destination = await handoffPendingInvite(
      deps({ getAssuranceLevel: async () => null }),
    );

    expect(postMock).toHaveBeenCalledTimes(1);
    expect(destination).toBe(INVITE_ACCEPTED_DESTINATION);
  });

  it("still attempts, without throwing, when the session read fails outright", async () => {
    installCookieJar({ [INVITE_COOKIE_NAME]: TOKEN });
    respondWith(200);

    const destination = await handoffPendingInvite(
      deps({
        getUser: async () => {
          throw new TypeError("Failed to fetch");
        },
      }),
    );

    expect(postMock).toHaveBeenCalledTimes(1);
    expect(destination).toBe(INVITE_ACCEPTED_DESTINATION);
  });
});

// Accounted's assertions with Fortknox's module paths and the API path of the password write.
const WEB = path.resolve(__dirname, "../../..");
const readWebFile = (file: string) =>
  readFileSync(path.join(WEB, file), "utf8");

describe.skip("reset-password page wiring (auth.web.01 ports the page)", () => {
  const src = () => readWebFile("src/routes/reset-password.tsx");

  it("calls the shared handoff rather than carrying its own copy", () => {
    const SRC = src();
    expect(SRC).toContain(
      'import { handoffPendingInvite } from "@/lib/auth/invite-handoff"',
    );
    expect(SRC).toContain("await handoffPendingInvite({");
    // The acceptance POST and the cookie writes belong to the shared helper.
    expect(SRC).not.toContain("/team/accept");
    expect(SRC).not.toContain("document.cookie");
  });

  it("runs the handoff only after the password has actually been saved", () => {
    const SRC = src();
    const passwordPost = SRC.indexOf('"/account/password"');
    const failureGuard = SRC.indexOf("if (!res.ok)");
    const handoff = SRC.indexOf("await handoffPendingInvite({");

    expect(passwordPost).toBeGreaterThan(-1);
    expect(failureGuard).toBeGreaterThan(passwordPost);
    expect(handoff).toBeGreaterThan(failureGuard);
  });

  it("hard-navigates to whatever the handoff returns", () => {
    expect(src()).toContain("window.location.href = inviteDestination");
  });

  it("never routes invite recovery through /onboarding", () => {
    // Comment lines are dropped so prose about it is not mistaken for a navigation.
    const code = src()
      .split("\n")
      .filter((line) => !/^\s*(\*|\/\/|\/\*)/.test(line));
    expect(code.join("\n")).not.toContain("/onboarding");
  });

  it("renders the shared invite wording instead of inventing its own", () => {
    const SRC = src();
    expect(SRC).toContain(
      'import { INVITE_PROBLEM_MESSAGE_KEYS } from "@/lib/auth/consume-invite-cookie"',
    );
    expect(SRC).toContain('useTranslations("invite")');
  });
});

describe.skip("invite problem wording (auth.web.01 copies the catalogues)", () => {
  const messages = (locale: "sv" | "en") =>
    JSON.parse(readWebFile(`src/messages/${locale}.json`)) as {
      invite: Record<string, string>;
    };

  for (const locale of ["sv", "en"] as const) {
    it(`has every problem title and body in ${locale}.json`, () => {
      const invite = messages(locale).invite;
      for (const { title, body } of Object.values(
        INVITE_PROBLEM_MESSAGE_KEYS,
      )) {
        expect(invite[title]).toBeTruthy();
        expect(invite[body]).toBeTruthy();
      }
    });
  }
});
