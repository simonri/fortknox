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
import type { SignerView, SigningRequestView } from "@/lib/signing/requests";
import sv from "@/messages/sv.json";
import { SigningRequestCard } from "./SigningRequestCard";

/** corporate.web.04 (no Accounted test renders this card): the states, each signer's line, Påminn and Ny länk, Avbryt signeringen, the sealed documents. */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
const toast = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast }),
}));
vi.mock("@/components/auth/HrefLink", () => ({
  Link: (props: React.ComponentProps<"a">) => <a {...props} />,
}));

const t = sv.signing;
const onChanged = vi.fn();
const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });
const refused = () =>
  json(
    { error: { code: "X", message: "Serverns mening.", message_en: "No." } },
    409,
  );
const signer = (over: Partial<SignerView> = {}): SignerView => ({
  signer_id: "s1",
  position: 1,
  name: "Anna",
  email: "anna@example.se",
  role_label: null,
  user_id: null,
  annual_report_signature_id: null,
  lock: "none",
  status: "pending",
  signed_at: null,
  bankid_name: null,
  declined_at: null,
  decline_reason: null,
  last_error_code: null,
  link_sent_at: null,
  last_reminded_at: null,
  ...over,
});
const request = (
  over: Partial<SigningRequestView> = {},
): SigningRequestView => ({
  signing_request_id: "r1",
  title: "Protokoll",
  message: null,
  state: "open",
  document_id: "d1",
  document_sha256: "ab",
  annual_report_version_id: null,
  created_by: "u1",
  created_via: "app",
  created_at: "2026-10-01T08:00:00Z",
  expires_at: "2026-10-15T08:00:00Z",
  completed_at: null,
  declined_at: null,
  cancelled_at: null,
  signed_document_id: null,
  evidence_document_id: null,
  signers: [signer()],
  ...over,
});
const show = (
  view: SigningRequestView = request(),
  props: { available?: boolean; showHeading?: boolean } = {},
) =>
  render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <SigningRequestCard
        request={view}
        available
        onChanged={onChanged}
        {...props}
      />
    </IntlProvider>,
  );
const click = async (name: string, scope: HTMLElement = document.body) => {
  await act(async () => {
    fireEvent.click(within(scope).getByRole("button", { name }));
  });
};
const text = () => document.body.textContent;
const has = (name: string) => screen.queryByRole("button", { name }) !== null;

beforeEach(() => {
  apiFetch.mockImplementation(async () => json({ data: {} }));
});
afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

describe("SigningRequestCard", () => {
  it.each([
    ["open", "1 av 2 har signerat"],
    ["completed", t.state_completed],
    ["cancelled", t.state_cancelled],
    ["expired", t.state_expired],
    ["declined", t.state_declined],
  ] as const)("says where a request that is %s stands", (state, label) => {
    show(
      request({
        state,
        signers: [signer({ status: "signed" }), signer({ signer_id: "s2" })],
      }),
    );
    expect(screen.getByText(label)).toBeTruthy();
    expect(text()).toContain(
      state === "open"
        ? "Skickad 1 okt. 2026, öppen till 15 okt. 2026"
        : "Skickad 1 okt. 2026",
    );
    expect(text()?.includes("öppen till")).toBe(state === "open");
    expect(has(t.cancel_request)).toBe(state === "open");
    expect(has(t.remind)).toBe(state === "open");
  });

  it("leaves the heading to the row above when asked to", () => {
    show(request(), { showHeading: false });
    expect(text()).not.toContain("Protokoll");
  });

  it("says where each signer stands", () => {
    show(
      request({
        signers: [
          signer({ status: "signed", signed_at: "2026-10-02T08:00:00Z" }),
          signer({ signer_id: "s2", status: "signed" }),
          signer({
            signer_id: "s3",
            status: "declined",
            decline_reason: "Fel belopp",
          }),
          signer({
            signer_id: "s4",
            last_error_code: "SIGNING_SIGNER_MISMATCH",
            lock: "personnummer",
          }),
          signer({
            signer_id: "s5",
            last_error_code: "SIGNING_NAME_MISMATCH",
          }),
          signer({ signer_id: "s6", email: null, user_id: "u2" }),
          signer({ signer_id: "s7", email: null }),
        ],
      }),
    );
    const rows = screen.getAllByRole("listitem").map((li) => li.textContent);
    expect(rows).toEqual([
      "Anna anna@example.seSignerade 2 okt. 2026",
      `Anna anna@example.se${t.signer_signed}`,
      `Anna anna@example.se${t.signer_declined}Skäl: Fel belopp`,
      `Anna anna@example.se${t.signer_locked}${t.signer_wrong_bankid}${t.remind}`,
      `Anna anna@example.se${t.signer_name_mismatch}${t.remind}`,
      `Anna${t.signer_pending}${t.signer_member_no_email}`,
      `Anna${t.signer_pending}${t.reissue}${t.signer_no_email}`,
    ]);
  });

  it("offers no reminder where signing is switched off", () => {
    show(
      request({
        signers: [signer(), signer({ signer_id: "s2", email: null })],
      }),
      { available: false },
    );
    expect(has(t.remind)).toBe(false);
    expect(has(t.reissue)).toBe(false);
    expect(has(t.cancel_request)).toBe(true);
  });

  it("reminds by mail and reads the requests again", async () => {
    apiFetch.mockResolvedValue(json({ data: { email_sent: true, url: null } }));
    show();
    await click(t.remind);
    expect(apiFetch.mock.calls[0]?.[0]).toBe(
      "/signing-requests/r1/signers/s1/remind",
    );
    expect(toast).toHaveBeenCalledExactlyOnceWith({
      title: "Påminnelse skickad till anna@example.se",
    });
    expect(onChanged).toHaveBeenCalledTimes(1);
  });

  it("shows the new link when the mail did not go out", async () => {
    apiFetch.mockResolvedValue(
      json({ data: { email_sent: false, url: "https://x.se/signera/n" } }),
    );
    show();
    await click(t.remind);
    expect(toast).toHaveBeenCalledExactlyOnceWith({
      title: t.remind_mail_failed,
      variant: "destructive",
    });
    expect(
      (screen.getByLabelText("Länk till Anna") as HTMLInputElement).value,
    ).toBe("https://x.se/signera/n");
  });

  it("makes a new link without an alarm for a signer with no address", async () => {
    apiFetch.mockResolvedValue(
      json({ data: { email_sent: false, url: "https://x.se/signera/n" } }),
    );
    show(request({ signers: [signer({ email: null })] }));
    await click(t.reissue);
    expect(toast).not.toHaveBeenCalled();
    expect(screen.getByLabelText("Länk till Anna")).toBeTruthy();
    expect(text()).toContain(
      "Ny länk till Anna. Den gamla länken fungerar inte längre.",
    );
  });

  it("says why a reminder was refused", async () => {
    apiFetch.mockResolvedValue(refused());
    show();
    await click(t.remind);
    expect(toast).toHaveBeenCalledExactlyOnceWith({
      title: t.remind_failed,
      description: "Serverns mening.",
      variant: "destructive",
    });
    expect(onChanged).not.toHaveBeenCalled();
    expect(has(t.remind)).toBe(true);
  });

  it("cancels only after the confirm", async () => {
    show();
    await click(t.cancel_request);
    const dialog = screen.getByRole("dialog");
    expect(dialog.textContent).toContain(t.cancel_confirm_body);
    await click(t.cancel_keep, dialog);
    expect(apiFetch).not.toHaveBeenCalled();
    await click(t.cancel_request);
    await click(t.cancel_confirm, screen.getByRole("dialog"));
    expect(apiFetch.mock.calls.map(([url]) => url)).toEqual([
      "/signing-requests/r1/cancel",
    ]);
    expect(toast).toHaveBeenCalledExactlyOnceWith({ title: t.cancelled });
    expect(onChanged).toHaveBeenCalledTimes(1);
  });

  it("says why a cancel was refused", async () => {
    apiFetch.mockResolvedValue(refused());
    show();
    await click(t.cancel_request);
    await click(t.cancel_confirm, screen.getByRole("dialog"));
    expect(toast).toHaveBeenCalledExactlyOnceWith({
      title: t.cancel_failed,
      description: "Serverns mening.",
      variant: "destructive",
    });
    expect(onChanged).not.toHaveBeenCalled();
  });

  it("links the sealed documents, and says they are on their way until both exist", () => {
    const done = request({ state: "completed", signed_document_id: "d2" });
    const { unmount } = show(done);
    expect(
      screen.getByRole("link", { name: t.signed_copy }).getAttribute("href"),
    ).toBe("/arkiv/dokument/d2");
    expect(text()).toContain(t.sealing);
    unmount();
    show({ ...done, evidence_document_id: "d3" });
    expect(
      screen
        .getByRole("link", { name: t.evidence_package })
        .getAttribute("href"),
    ).toBe("/arkiv/dokument/d3");
    expect(text()).not.toContain(t.sealing);
  });
});
