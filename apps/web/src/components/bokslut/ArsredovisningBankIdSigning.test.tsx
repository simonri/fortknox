// @vitest-environment jsdom
// Fortknox: Accounted has no test of the panel. The signing client, the request card and the link field are corporate's
// stubs (corporate.web.04, .05), mocked here with their contracts.
import {
  act,
  cleanup,
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
} from "@testing-library/react";
import type { ComponentProps } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { SignatureRequest } from "@/lib/bokslut/arsredovisning/signature-service";
import type { SigningRequestView } from "@/lib/signing/requests";
import sv from "@/messages/sv.json";
import {
  ArsredovisningBankIdSigning,
  useVersionSigningRequests,
} from "./ArsredovisningBankIdSigning";

const client = vi.hoisted(() => ({
  listSigningRequests: vi.fn(),
  getSigningRequest: vi.fn(),
  cancelSigningRequest: vi.fn(),
  requestArsredovisningSigning: vi.fn(),
  fetchCompanyMemberOptions: vi.fn(),
}));
vi.mock("@/components/signing/signing-client", async (original) => ({
  ...(await original<typeof import("@/components/signing/signing-client")>()),
  ...client,
}));
vi.mock("@/components/signing/signer-fields", async (original) => ({
  ...(await original<typeof import("@/components/signing/signer-fields")>()),
  personalNumberValid: (value: string) => value === "giltigt",
}));
vi.mock("@/components/signing/CopyLink", () => ({
  CopyLink: ({ url, label }: { url: string; label: string }) => (
    <input readOnly value={url} aria-label={label} />
  ),
}));
vi.mock("@/components/signing/SigningRequestCard", () => ({
  SigningRequestCard: ({ request }: { request: SigningRequestView }) => (
    <p>{`card ${request.signing_request_id}`}</p>
  ),
}));
const push = vi.hoisted(() => vi.fn());
vi.mock("@/lib/navigation/app-router", () => ({
  useAppRouter: () => ({ push }),
}));
vi.mock("@tanstack/react-router", async (original) => ({
  ...(await original<typeof import("@tanstack/react-router")>()),
  Link: ({ to, children }: { to: string; children: React.ReactNode }) => (
    <a href={to}>{children}</a>
  ),
}));
const lock = vi.hoisted(() => ({ canWrite: true, lockedTitle: undefined }));
vi.mock("@/components/ui/viewer-lock", () => ({ useViewerLock: () => lock }));

const strings = sv.annualReportSigning;

const slot = (
  id: string,
  name: string,
  status: SignatureRequest["status"] = "pending",
): SignatureRequest => ({
  id,
  user_id: null,
  company_id: "c1",
  fiscal_period_id: "p1",
  role: "Styrelseledamot",
  signer_name: name,
  status,
  signed_at: null,
  created_at: "",
  updated_at: "",
  annual_report_version_id: "v1",
  signing_method: null,
  evidence_reference: null,
  evidence_recorded_at: null,
});

const request = (
  id: string,
  over: Partial<SigningRequestView> = {},
): SigningRequestView => ({
  signing_request_id: id,
  title: "Årsredovisning",
  message: null,
  state: "open",
  document_id: "d",
  document_sha256: "x",
  annual_report_version_id: "v1",
  created_by: "u1",
  created_via: "app",
  created_at: "2026-03-01T10:00:00Z",
  expires_at: "2026-03-15T10:00:00Z",
  completed_at: null,
  declined_at: null,
  cancelled_at: null,
  signed_document_id: null,
  evidence_document_id: null,
  signers: [],
  ...over,
});

const signer = (
  id: string,
  slotId: string,
  over: Record<string, unknown> = {},
) => ({
  signer_id: id,
  position: 1,
  name: `Signer ${id}`,
  email: null,
  annual_report_signature_id: slotId,
  lock: "none",
  email_sent: false,
  url: null,
  ...over,
});

const onChanged = vi.fn();
type Props = ComponentProps<typeof ArsredovisningBankIdSigning>;
const mount = async (props: Partial<Props> = {}) => {
  const view = render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <ArsredovisningBankIdSigning
        fiscalPeriodId="p1"
        versionId="v1"
        slots={[slot("s1", "Anna Alm"), slot("s2", "Bo Berg")]}
        requests={[]}
        track={{ kind: "none" }}
        available
        onChanged={onChanged}
        {...props}
      />
    </IntlProvider>,
  );
  await act(async () => undefined);
  return view;
};

beforeEach(() => {
  client.fetchCompanyMemberOptions.mockResolvedValue([
    { user_id: "u1", email: "anna@x.se", is_current_user: true },
    { user_id: "u2", email: "bo@x.se", is_current_user: false },
  ]);
  client.cancelSigningRequest.mockResolvedValue({});
});
afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

describe("useVersionSigningRequests", () => {
  it("is null while loading, and reads an unsealed completed request once by id", async () => {
    const unsealed = request("r1", { state: "completed" });
    const sealed = {
      ...unsealed,
      signed_document_id: "a",
      evidence_document_id: "b",
    };
    client.listSigningRequests.mockResolvedValue([unsealed, request("r2")]);
    client.getSigningRequest.mockResolvedValue(sealed);
    const { result } = renderHook(() => useVersionSigningRequests("v1", 0));
    expect(result.current).toBeNull();
    await waitFor(() =>
      expect(result.current).toEqual([sealed, request("r2")]),
    );
    expect(client.listSigningRequests).toHaveBeenCalledWith({
      annualReportVersionId: "v1",
    });
    expect(client.getSigningRequest.mock.calls).toEqual([["r1"]]);
  });

  it("reads requests that cannot be read as none, and asks nothing without a version", async () => {
    client.listSigningRequests.mockRejectedValue(new Error("x"));
    const { result } = renderHook(() => useVersionSigningRequests("v1", 0));
    await waitFor(() => expect(result.current).toEqual([]));
    client.listSigningRequests.mockClear();
    expect(
      renderHook(() => useVersionSigningRequests(null, 0)).result.current,
    ).toEqual([]);
    expect(client.listSigningRequests).not.toHaveBeenCalled();
  });
});

describe("ArsredovisningBankIdSigning", () => {
  it("renders nothing where signing is not open and nothing was sent", async () => {
    const { container } = await mount({ available: false });
    expect(container.innerHTML).toBe("");
  });

  it("only says so for a version signed by hand", async () => {
    await mount({ track: { kind: "manual" } });
    expect(screen.getByText(strings.blocked_by_manual)).toBeTruthy();
    expect(screen.queryByRole("button", { name: strings.send })).toBeNull();
  });

  it("mails the board one request, cancelling an expired one first, and shows the links nobody was mailed", async () => {
    client.requestArsredovisningSigning.mockResolvedValue({
      signing_request_id: "r9",
      signers: [
        signer("g1", "s1", {
          name: "Anna Alm",
          email: "anna@y.se",
          email_sent: true,
        }),
        signer("g2", "s2", { name: "Bo Berg", url: "https://x.se/signera/t" }),
      ],
    });
    await mount({ requests: [request("old", { state: "expired" })] });
    fireEvent.change(screen.getByLabelText("E-post till Anna Alm"), {
      target: { value: " anna@y.se " },
    });
    fireEvent.click(screen.getAllByRole("button", { name: strings.pn_add })[0]);
    fireEvent.change(screen.getByLabelText("Personnummer för Anna Alm"), {
      target: { value: "giltigt" },
    });
    fireEvent.click(screen.getByRole("button", { name: strings.send }));
    expect(
      ((await screen.findByLabelText("Länk till Bo Berg")) as HTMLInputElement)
        .value,
    ).toBe("https://x.se/signera/t");
    expect(client.cancelSigningRequest.mock.calls).toEqual([["old"]]);
    expect(client.requestArsredovisningSigning).toHaveBeenCalledWith(
      "p1",
      "v1",
      {
        signers: [
          {
            signatureId: "s1",
            email: "anna@y.se",
            userId: null,
            personalNumber: "giltigt",
          },
          {
            signatureId: "s2",
            email: null,
            userId: null,
            personalNumber: null,
          },
        ],
        message: null,
        expiresInDays: 14,
        sendEmail: true,
      },
    );
    expect(onChanged).toHaveBeenCalledTimes(1);
    expect(push).not.toHaveBeenCalled();
  });

  it("refuses the same address twice", async () => {
    await mount();
    for (const name of ["Anna Alm", "Bo Berg"])
      fireEvent.change(screen.getByLabelText(`E-post till ${name}`), {
        target: { value: "a@x.se" },
      });
    fireEvent.click(screen.getByRole("button", { name: strings.send }));
    expect(
      screen.getByLabelText("E-post till Bo Berg").getAttribute("aria-invalid"),
    ).toBe("true");
    expect(screen.getByText(/ingen två gånger/)).toBeTruthy();
    expect(client.requestArsredovisningSigning).not.toHaveBeenCalled();
  });

  it("signs in one sitting when the person at the screen is the whole board", async () => {
    client.requestArsredovisningSigning.mockResolvedValue({
      signing_request_id: "r9",
      signers: [signer("g1", "s1"), signer("g2", "s2")],
    });
    await mount();
    fireEvent.click(screen.getAllByRole("button", { name: strings.its_me })[0]);
    fireEvent.click(screen.getByRole("button", { name: strings.its_me }));
    expect(screen.getByText(strings.outcome_one_sitting)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: strings.sign_now }));
    await waitFor(() => expect(push).toHaveBeenCalledWith("/signering/g1"));
    const input = client.requestArsredovisningSigning.mock.calls[0][2];
    expect(input.sendEmail).toBe(false);
    expect(input.signers[0]).toEqual({
      signatureId: "s1",
      email: null,
      userId: "u1",
      personalNumber: null,
    });
    expect(onChanged).not.toHaveBeenCalled();
  });

  it("shows an open request instead of the form, with the person's own turn", async () => {
    const open = request("r1", {
      signers: [
        {
          signer_id: "g1",
          user_id: "u1",
          status: "pending",
          last_error_code: "SIGNING_NAME_MISMATCH",
        } as SigningRequestView["signers"][number],
      ],
    });
    await mount({
      requests: [open],
      track: { kind: "bankid", open },
    });
    expect(screen.getByText("card r1")).toBeTruthy();
    expect(
      screen.getByRole("link", { name: strings.sign_now }).getAttribute("href"),
    ).toBe("/signering/g1");
    expect(screen.getByText(strings.name_mismatch_attn)).toBeTruthy();
    expect(screen.queryByRole("button", { name: strings.send })).toBeNull();
  });

  it("points to the årsstämma once everyone has signed", async () => {
    await mount({ slots: [slot("s1", "Anna Alm", "signed")] });
    expect(screen.getByText(strings.all_signed)).toBeTruthy();
    expect(
      screen.getByRole("link", { name: strings.go_agm }).getAttribute("href"),
    ).toMatch(/^#.*agm/);
  });
});
