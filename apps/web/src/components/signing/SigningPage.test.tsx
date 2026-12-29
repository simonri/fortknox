// @vitest-environment jsdom
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { SignerPageData } from "@/lib/signing/ceremony";
import sv from "@/messages/sv.json";
import type { SigningDocumentProps } from "./SigningDocument";
import { SigningPage, type SigningPageProps } from "./SigningPage";
import { memberSignerBase, signerTokenBase } from "./signing-client";

/** corporate.web.04 (no Accounted test renders this page): the reading gate, the BankID ceremony and its polling, declining, the end states and the file links. */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
const openApiFile = vi.hoisted(() => vi.fn());
vi.mock("@/lib/bookkeeping/api-file", () => ({ openApiFile }));
const downloadFile = vi.hoisted(() => vi.fn());
vi.mock("@/lib/browser/download-file", () => ({ downloadFile }));
const toast = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast }),
}));
vi.mock("@/components/auth/HrefLink", () => ({
  Link: (props: React.ComponentProps<"a">) => <a {...props} />,
}));
vi.mock("@/components/auth/BankIdQrCode", () => ({
  BankIdQrCode: (p: { qrStartToken: string; qrStartSecret: string }) => (
    <div data-testid="qr">{`${p.qrStartToken}/${p.qrStartSecret}`}</div>
  ),
}));
/** The document is its own component with its own tests: here it only reports what the page listens to. */
let doc: SigningDocumentProps;
vi.mock("./SigningDocument", () => ({
  SigningDocument: (props: SigningDocumentProps) => {
    doc = props;
    return <div data-testid="document" />;
  },
}));

const t = sv.signing_page;
const BASE = signerTokenBase("tok/1");
const fill = (text: string, values: Record<string, string>) =>
  Object.entries(values).reduce((s, [k, v]) => s.replaceAll(`{${k}}`, v), text);
const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });
const refusal = (code: string, status = 409, message = "Serverns mening.") =>
  json({ error: { code, message, message_en: "The server." } }, status);

const PENDING = {
  position: 1,
  name: "Anna Andersson",
  role_label: "Ordförande",
  status: "pending" as const,
  signed_at: null,
};
type Over = {
  request?: Partial<SignerPageData["request"]>;
  signer?: Partial<SignerPageData["signer"]>;
  signers?: SignerPageData["signers"];
};
const page = (over: Over = {}): SignerPageData => ({
  request: {
    title: "Styrelseprotokoll",
    message: null,
    company_name: "Exempel Bolaget AB",
    logo_url: null,
    platform_name: "Fortknox",
    requester: "Bo Berg",
    sent_at: "2026-10-01T08:00:00Z",
    file_name: "protokoll.pdf",
    sha256: "0123456789abcdef".repeat(4),
    state: "open",
    expires_at: "2026-10-15T08:00:00Z",
    signed_copy: false,
    ...over.request,
  },
  signer: {
    ...PENDING,
    bankid_name: null,
    locked: false,
    last_error_code: null,
    ...over.signer,
  },
  signers: over.signers ?? [
    PENDING,
    {
      position: 2,
      name: "Carl Cederlund",
      role_label: null,
      status: "declined",
      signed_at: null,
    },
  ],
});

let answers: Record<string, () => Response | Promise<Response>>;
const calls = (path: string) =>
  apiFetch.mock.calls.filter(([url]) => url === `${BASE}${path}`);
const show = (
  initial: SignerPageData = page(),
  props: Partial<SigningPageProps> = {},
) =>
  render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <SigningPage
        basePath={BASE}
        initial={initial}
        variant="public"
        {...props}
      />
    </IntlProvider>,
  );
const button = (name: string) =>
  screen.getByRole("button", { name }) as HTMLButtonElement;
const click = async (name: string) => {
  await act(async () => {
    fireEvent.click(button(name));
  });
};
const read = (pages = 3) =>
  act(() => {
    doc.onLoaded(pages);
    doc.onReachedEnd();
  });
const poll = (times = 1) =>
  act(async () => {
    await vi.advanceTimersByTimeAsync(1000 * times);
  });
const text = () => document.body.textContent;
const begin = async () => {
  read();
  await click(t.sign_with_bankid);
};

beforeEach(() => {
  vi.useFakeTimers();
  answers = {
    "": () => json({ data: page() }),
    "/start": () =>
      json({
        data: {
          auto_start_token: "auto",
          qr_start_token: "qt",
          qr_start_secret: "qs",
          expires_at: "x",
        },
      }),
    "/poll": () =>
      json({
        data: {
          state: "pending",
          hint_code: null,
          qr_start_token: null,
          qr_start_secret: null,
        },
      }),
    "/cancel": () => json({ data: { cancelled: true } }),
    "/decline": () => json({ data: { declined: true } }),
  };
  apiFetch.mockImplementation(async (url: string) =>
    answers[url.slice(BASE.length)](),
  );
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.resetAllMocks();
});

describe("SigningPage: reading", () => {
  it("shows who asks, everyone asked and the short fingerprint, in full on request", async () => {
    show(
      page({ request: { message: "Läs punkt 4" }, signer: { locked: true } }),
    );
    expect(screen.getByRole("heading", { level: 1 }).textContent).toBe(
      "Styrelseprotokoll",
    );
    expect(text()).toContain("Bo Berg ber dig läsa och signera dokumentet.");
    expect(text()).toContain("”Läs punkt 4”");
    expect(text()).toContain("via Fortknox");
    expect(screen.getAllByText("EB")).toHaveLength(1); // the company's tile: AB says nothing
    const items = screen.getAllByRole("listitem").map((li) => li.textContent);
    expect(items).toEqual([
      "AAAnna AnderssonDu, OrdförandeVäntar",
      "CCCarl CederlundAvböjt",
    ]);
    expect(text()).toContain(t.locked_note);
    expect(text()).toContain("1 oktober, Bo Berg");
    expect(text()).toContain("15 oktober 2026");
    expect(screen.getByText("0123456789abcdef")).toBeTruthy();
    await click(t.fingerprint_full);
    expect(screen.getByText("0123456789abcdef".repeat(4))).toBeTruthy();
    expect(button(t.fingerprint_short)).toBeTruthy();
  });

  it("names the company once when it asks in its own name, and falls back from a broken logo", () => {
    const { container } = show(
      page({
        request: {
          requester: "Exempel Bolaget AB",
          logo_url: "https://x.se/l.png",
        },
      }),
    );
    expect(text()).toContain(
      "Exempel Bolaget AB ber dig läsa och signera dokumentet.",
    );
    const logo = container.querySelector(
      'img[src="https://x.se/l.png"]',
    ) as HTMLImageElement;
    fireEvent.error(logo);
    expect(screen.getByText("EB")).toBeTruthy();
  });

  it("unlocks Signera only at the end of the document", () => {
    show();
    expect(doc.url).toBe("/signera/tok%2F1/document");
    expect(text()).toContain(t.gate_loading);
    expect(button(t.sign_with_bankid).disabled).toBe(true);
    act(() => {
      doc.onLoaded(3);
      doc.onPage(2);
    });
    expect(text()).toContain("Bläddra igenom alla 3 sidor för att signera.");
    expect(text()).toContain("Sida 2 av 3");
    expect(text()).toContain("Det har 3 sidor.");
    expect(text()).toContain("protokoll.pdf, 3 sidor");
    expect(button(t.sign_with_bankid).disabled).toBe(true);
    expect(button(t.scroll_next_label)).toBeTruthy();
    act(() => doc.onReachedEnd());
    expect(text()).toContain(t.gate_read);
    expect(button(t.sign_with_bankid).disabled).toBe(false);
    expect(
      screen.queryByRole("button", { name: t.scroll_next_label }),
    ).toBeNull();
  });

  it("unlocks on opening the file itself when the document cannot be drawn", () => {
    show();
    act(() => doc.onFailed());
    expect(text()).toContain(t.gate_open_file);
    expect(button(t.sign_with_bankid).disabled).toBe(true);
    act(() => doc.onOpened());
    expect(button(t.sign_with_bankid).disabled).toBe(false);
  });

  it("scrolls the window on by three quarters of a screen, still for reduced motion", async () => {
    const scrollBy = vi.fn();
    vi.stubGlobal("scrollBy", scrollBy);
    vi.stubGlobal("innerHeight", 1000);
    vi.stubGlobal("matchMedia", () => ({ matches: true }));
    show();
    act(() => doc.onLoaded(3));
    await click(t.scroll_next_label);
    expect(scrollBy).toHaveBeenCalledWith({ top: 750, behavior: "auto" });
  });

  it("downloads the document under its name, and says why when it cannot", async () => {
    downloadFile.mockResolvedValue({
      ok: false,
      reason: "server",
      message: "Nej.",
    });
    show();
    const link = screen.getByRole("link", { name: t.download });
    expect(link.getAttribute("href")).toMatch(
      /^http.*\/signera\/tok%2F1\/document$/,
    );
    await act(async () => {
      // The click fetches the file: the browser must not follow the link too.
      expect(fireEvent.click(link)).toBe(false);
    });
    expect(downloadFile).toHaveBeenCalledWith(
      expect.objectContaining({
        url: link.getAttribute("href"),
        filename: "protokoll.pdf",
      }),
    );
    expect(toast).toHaveBeenCalledWith({
      title: "Nej.",
      variant: "destructive",
    });
  });
});

describe("SigningPage: BankID", () => {
  it("shows the QR, adopts fresh tokens and hints, and ends signed", async () => {
    show();
    await begin();
    expect(calls("/start")).toHaveLength(1);
    expect(screen.getByTestId("qr").textContent).toBe("qt/qs");
    expect(text()).toContain(
      "Du signerar dokumentet som Anna Andersson, Ordförande.",
    );
    expect(text()).toContain(t.hint_scan_qr);
    answers["/poll"] = () =>
      json({
        data: {
          state: "pending",
          hint_code: "started",
          qr_start_token: "qt2",
          qr_start_secret: "qs2",
        },
      });
    await poll();
    expect(screen.getByTestId("qr").textContent).toBe("qt2/qs2");
    expect(text()).toContain(t.hint_started);
    answers["/poll"] = () =>
      json({
        data: {
          state: "pending",
          hint_code: "userSign",
          qr_start_token: null,
          qr_start_secret: null,
        },
      });
    await poll();
    expect(screen.queryByTestId("qr")).toBeNull();
    expect(text()).toContain(t.hint_user_sign);

    const signed = {
      ...PENDING,
      status: "signed" as const,
      signed_at: "2026-10-02T07:30:00Z",
    };
    answers["/poll"] = () =>
      json({
        data: {
          state: "signed",
          signed_at: signed.signed_at,
          completed: false,
        },
      });
    answers[""] = () =>
      json({
        data: page({
          signer: { ...signed, bankid_name: "ANNA ANDERSSON" },
          signers: [signed],
        }),
      });
    await poll();
    expect(calls("")).toHaveLength(1);
    expect(screen.getByRole("heading", { level: 1 }).textContent).toBe(
      t.signed_title,
    );
    expect(text()).toContain(
      "Styrelseprotokoll. Du signerade 2 oktober 2026 kl. 09:30 med BankID som ANNA ANDERSSON.",
    );
    expect(text()).toContain(t.signed_waiting_others);
    expect(text()).toContain("Signerat via Fortknox");
    const polls = calls("/poll").length;
    await poll(3);
    expect(calls("/poll")).toHaveLength(polls);
  });

  it("opens the BankID app on a phone, with the QR one switch away", async () => {
    vi.stubGlobal("navigator", {
      userAgent: "Mozilla/5.0 (Linux; Android 15)",
    });
    show();
    await begin();
    expect(screen.queryByTestId("qr")).toBeNull();
    expect(text()).toContain(t.hint_open_app);
    expect(
      screen.getByRole("link", { name: t.open_bankid }).getAttribute("href"),
    ).toBe("https://app.bankid.com/?autostarttoken=auto&redirect=null");
    await click(t.switch_to_qr);
    expect(screen.getByTestId("qr")).toBeTruthy();
    await click(t.switch_to_same_device);
    expect(screen.queryByTestId("qr")).toBeNull();
  });

  it.each([
    [{ hint_code: "userCancel", code: null }, t.hint_failed_user_cancel],
    [{ hint_code: "expiredTransaction", code: null }, t.hint_failed_expired],
    [{ hint_code: "startFailed", code: null }, t.hint_failed_start],
    [{ hint_code: "certificateErr", code: null }, t.hint_failed_certificate],
    [{ hint_code: "cancelled", code: null }, t.hint_failed_cancelled],
    [
      { hint_code: "userCancel", code: "SIGNING_SIGNER_MISMATCH" },
      t.error_wrong_bankid,
    ],
    [
      { hint_code: null, code: "SIGNING_NAME_MISMATCH" },
      fill(t.error_name_mismatch, { requester: "Bo Berg" }),
    ],
    [{ hint_code: null, code: null }, t.error_generic],
  ])("says why a signing failed: %o", async (failed, message) => {
    answers["/poll"] = () => json({ data: { state: "failed", ...failed } });
    show();
    await begin();
    await poll();
    expect(text()).toContain(message);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(button(t.try_again).disabled).toBe(false);
  });

  it.each([
    ["SIGNING_SIGNER_MISMATCH", t.error_lock_unavailable],
    ["SIGNING_RATE_LIMITED", t.error_rate_limited],
    ["SIGNING_UNAVAILABLE", t.error_unavailable],
    ["SOMETHING_ELSE", "Serverns mening."],
  ])("says why a start was refused: %s", async (code, message) => {
    answers["/start"] = () => refusal(code);
    show();
    await begin();
    expect(text()).toContain(fill(message, { requester: "Bo Berg" }));
    await poll(2);
    expect(calls("/poll")).toHaveLength(0);
  });

  it("gives up after eight missed polls in a row, not before", async () => {
    show();
    await begin();
    answers["/poll"] = () => Promise.reject(new Error("offline"));
    await poll(7);
    expect(screen.getByTestId("qr")).toBeTruthy();
    answers["/poll"] = () =>
      json({
        data: {
          state: "pending",
          hint_code: null,
          qr_start_token: null,
          qr_start_secret: null,
        },
      });
    await poll();
    answers["/poll"] = () => refusal("INTERNAL", 500);
    await poll(7);
    expect(screen.getByTestId("qr")).toBeTruthy();
    answers["/poll"] = () => Promise.reject(new Error("offline"));
    await poll();
    expect(screen.queryByTestId("qr")).toBeNull();
    expect(text()).toContain(t.error_provider);
  });

  it("ends at once on a definitive refusal", async () => {
    answers["/poll"] = () => refusal("SIGNING_RECORD_FAILED", 500);
    show();
    await begin();
    await poll();
    expect(text()).toContain(t.error_sign_again);
    expect(calls("/poll")).toHaveLength(1);
  });

  it("reads the page again when the request closed meanwhile", async () => {
    answers["/start"] = () => refusal("SIGNING_REQUEST_CLOSED");
    answers[""] = () =>
      json({ data: page({ request: { state: "cancelled" } }) });
    show();
    await begin();
    expect(text()).toContain(t.closed_cancelled_title);
    expect(text()).toContain("Bo Berg har avbrutit signeringen.");
  });

  it("says the link no longer opens on a 404", async () => {
    answers["/poll"] = () => refusal("NOT_FOUND", 404);
    show();
    await begin();
    await poll();
    expect(text()).toContain(t.link_gone_title);
    expect(screen.queryAllByRole("listitem")).toHaveLength(0);
    expect(screen.queryByRole("link", { name: t.open_document })).toBeNull();
  });

  it("stops the signing and its polling on Avbryt", async () => {
    show();
    await begin();
    await click(t.cancel_signing);
    expect(calls("/cancel")).toHaveLength(1);
    expect(screen.queryByRole("dialog")).toBeNull();
    await poll(3);
    expect(calls("/poll")).toHaveLength(0);
    expect(button(t.sign_with_bankid).disabled).toBe(false);
  });

  it("says what went wrong the last time, on a fresh visit", () => {
    show(page({ signer: { last_error_code: "SIGNING_SIGNER_MISMATCH" } }));
    read();
    expect(text()).toContain(t.error_wrong_bankid);
    expect(button(t.sign_with_bankid)).toBeTruthy();
  });
});

describe("SigningPage: declining", () => {
  it("sends the trimmed reason and reads the page again", async () => {
    answers[""] = () =>
      json({ data: page({ signer: { status: "declined" } }) });
    show();
    await click(t.decline_link);
    fireEvent.change(screen.getByLabelText(t.decline_reason_label), {
      target: { value: " Fel belopp " },
    });
    await click(t.decline_confirm);
    expect(JSON.parse(calls("/decline")[0]?.[1].body)).toEqual({
      reason: "Fel belopp",
    });
    expect(text()).toContain(t.declined_title);
  });

  it("keeps the dialog with the server's sentence on a refusal, and sends null without a reason", async () => {
    answers["/decline"] = () => refusal("SOMETHING_ELSE");
    show();
    await click(t.decline_link);
    await click(t.decline_confirm);
    expect(JSON.parse(calls("/decline")[0]?.[1].body)).toEqual({
      reason: null,
    });
    expect(
      within(screen.getByRole("dialog")).getByText("Serverns mening."),
    ).toBeTruthy();
    await click(t.decline_back);
    expect(screen.queryByRole("dialog")).toBeNull();
    await click(t.decline_link);
    expect(screen.queryByText("Serverns mening.")).toBeNull();
  });
});

describe("SigningPage: end states", () => {
  const SIGNED = {
    ...PENDING,
    status: "signed" as const,
    signed_at: "2026-10-02T07:30:00Z",
  };

  it("offers the signed copy once everyone has signed, with the times of one day", async () => {
    downloadFile.mockResolvedValue({ ok: true, filename: "x.pdf" });
    show(
      page({
        request: { state: "completed", signed_copy: true, title: "Avtal!" },
        signer: SIGNED,
        signers: [
          SIGNED,
          {
            ...SIGNED,
            position: 2,
            name: "Carl",
            role_label: null,
            signed_at: "2026-10-02T09:00:00Z",
          },
        ],
      }),
    );
    expect(text()).toContain(
      "Avtal! Du signerade 2 oktober 2026 kl. 09:30 med BankID.",
    );
    expect(text()).toContain("den skickas till din e-post om Bo Berg");
    expect(screen.getAllByRole("listitem").map((li) => li.textContent)).toEqual(
      ["Anna Andersson, Ordförande (du)09:30", "Carl11:00"],
    );
    await act(async () => {
      fireEvent.click(
        screen.getByRole("link", { name: t.download_signed_copy }),
      );
    });
    expect(downloadFile.mock.calls[0]?.[0].url).toMatch(
      /\/signera\/tok%2F1\/document\?copy=signed$/,
    );
    expect(downloadFile.mock.calls[0]?.[0].preferServerFilename).toBe(true);
  });

  it("dates the signatures when they span days, and opens the document while there is no copy", async () => {
    openApiFile.mockResolvedValue({
      ok: false,
      status: 404,
      body: { error: { code: "X", message: "Borta.", message_en: "Gone." } },
    });
    show(
      page({
        request: { state: "completed" },
        signer: SIGNED,
        signers: [
          SIGNED,
          {
            ...SIGNED,
            position: 2,
            name: "Carl",
            role_label: null,
            signed_at: "2026-10-03T09:00:00Z",
          },
        ],
      }),
    );
    expect(screen.getAllByRole("listitem")[1]?.textContent).toMatch(
      /^Carl3 okt\.?.* 11:00$/,
    );
    expect(
      screen.queryByRole("link", { name: t.download_signed_copy }),
    ).toBeNull();
    await act(async () => {
      fireEvent.click(screen.getByRole("link", { name: t.open_document }));
    });
    expect(openApiFile).toHaveBeenCalledWith("/signera/tok%2F1/document", {
      newTab: true,
    });
    expect(toast).toHaveBeenCalledWith({
      title: "Borta.",
      variant: "destructive",
    });
  });

  it.each([
    ["expired", t.closed_expired_title],
    ["declined", t.closed_declined_by_other_title],
    ["completed", t.closed_completed_title],
  ] as const)("says the request is %s", (state, title) => {
    show(page({ request: { state } }));
    expect(screen.getByRole("heading", { level: 1 }).textContent).toBe(title);
    if (state === "expired") expect(text()).toContain("15 oktober 2026");
  });

  it("points a signed member to the next step, inside the panel", () => {
    show(page({ signer: SIGNED, signers: [SIGNED] }), {
      basePath: memberSignerBase("s1"),
      variant: "member",
      nextStep: {
        body: "Stämman är nästa.",
        href: "/next?p=1",
        label: "Vidare",
      },
    });
    expect(text()).toContain("Stämman är nästa.");
    expect(
      screen.getByRole("link", { name: "Vidare" }).getAttribute("href"),
    ).toBe("/next?p=1");
    expect(screen.getByRole("heading", { level: 1 }).textContent).toBe(
      "Styrelseprotokoll",
    );
    expect(text()).not.toContain("Signerat via");
  });

  it("reads and signs inside the panel through the member door", () => {
    show(page(), { basePath: memberSignerBase("s1"), variant: "member" });
    expect(doc.url).toBe("/signing/me/s1/document");
    expect(text()).not.toContain(t.footer_personal);
    expect(text()).toContain(t.nothing_signed_until);
  });
});
