// @vitest-environment jsdom
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
} from "@testing-library/react";
import type { ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import sv from "@/messages/sv.json";
import { RequestSignatureDialog } from "./RequestSignatureDialog";
import { listSigningRequests, remindSigner } from "./signing-client";

/** corporate.web.04 (no Accounted test renders this dialog): the rows and their checks, what is sent, who got a mail, the links to copy, the month's limit; and the signing client's sender calls. */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
const toast = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast }),
}));
// The kit's menu is Radix's, which jsdom cannot open: driven as native elements.
vi.mock("@fortknox/ui/components/dropdown-menu", () => {
  const pass = ({ children }: { children: ReactNode }) => <>{children}</>;
  return {
    DropdownMenu: pass,
    DropdownMenuTrigger: pass,
    DropdownMenuContent: pass,
    DropdownMenuLabel: pass,
    DropdownMenuSeparator: () => null,
    DropdownMenuItem: ({
      children,
      onSelect,
    }: {
      children: ReactNode;
      onSelect: () => void;
    }) => (
      <button type="button" onClick={onSelect}>
        {children}
      </button>
    ),
  };
});

const t = sv.signing;
const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });
const signer = (over: Record<string, unknown>) => ({
  signer_id: "s1",
  position: 1,
  name: "Anna",
  email: null,
  annual_report_signature_id: null,
  lock: "none",
  email_sent: false,
  url: null,
  ...over,
});
let members: unknown[] = [];
let answer: () => Response;
const onCreated = vi.fn();
const onOpenChange = vi.fn();

const show = async () => {
  render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <RequestSignatureDialog
        documentId="d1"
        fileName="Styrelseprotokoll 2026-10.pdf"
        onOpenChange={onOpenChange}
        onCreated={onCreated}
      />
    </IntlProvider>,
  );
  await act(async () => {});
};
const click = async (name: string) => {
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name }));
  });
};
const nth = (text: string, n: number) => text.replace("{n}", String(n));
const field = (label: string) =>
  label === t.field_days
    ? screen.getByRole("spinbutton") // its label holds the hint too
    : screen.getByLabelText(label);
const type = (label: string, value: string) =>
  fireEvent.change(field(label), { target: { value } });
const posts = () =>
  apiFetch.mock.calls.filter(([url]) => url === "/signing-requests");

beforeEach(() => {
  members = [];
  answer = () => json({ data: { title: "Protokoll", signers: [signer({})] } });
  apiFetch.mockImplementation(async (url: string) =>
    url === "/company/members" ? json({ data: { members } }) : answer(),
  );
});
afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

describe("RequestSignatureDialog", () => {
  it("sends the title from the file name and the typed signer", async () => {
    await show();
    expect(
      (screen.getByLabelText(t.field_title) as HTMLInputElement).value,
    ).toBe("Styrelseprotokoll 2026-10");
    type(nth(t.signer_name_label, 1), " Anna ");
    type(nth(t.signer_email_label, 1), "anna@example.se");
    await click(t.signer_pn_add);
    type(t.field_message, " Läs punkt 4 ");
    type(t.field_days, "7");
    expect(document.body.textContent).toContain(
      "Undertecknaren får ett mejl med en personlig länk. Signeringen är öppen i 7 dagar.",
    );
    type(nth(t.signer_pn_label, 1), "19500118-2046");
    await click(t.send);
    expect(posts()).toHaveLength(1);
    const init = posts()[0]?.[1];
    expect(init.method).toBe("POST");
    expect(init.headers).toEqual({ "Content-Type": "application/json" });
    expect(JSON.parse(init.body)).toEqual({
      document_id: "d1",
      title: "Styrelseprotokoll 2026-10",
      message: "Läs punkt 4",
      expires_in_days: 7,
      send_email: true,
      signers: [
        {
          name: "Anna",
          email: "anna@example.se",
          role_label: null,
          user_id: null,
          personal_number: "19500118-2046",
        },
      ],
    });
    expect(onCreated).toHaveBeenCalledTimes(1);
  });

  it("sends nothing while a row is wrong: no name, a shared address, a bad personnummer, too many days", async () => {
    await show();
    const refused = async () => {
      await click(t.send);
      expect(posts()).toHaveLength(0);
      expect(
        screen.getByText(t.form_invalid.replace("{max}", "90")),
      ).toBeTruthy();
    };
    await refused();
    type(nth(t.signer_name_label, 1), "Anna");
    type(nth(t.signer_email_label, 1), "anna@example.se");
    await click(t.signer_add);
    type(nth(t.signer_name_label, 2), "Bo");
    type(nth(t.signer_email_label, 2), "ANNA@example.se");
    const invalid = (label: string) =>
      field(label).getAttribute("aria-invalid");
    expect(invalid(nth(t.signer_email_label, 1))).toBeNull();
    expect(invalid(nth(t.signer_email_label, 2))).toBe("true");
    type(nth(t.signer_email_label, 2), "");
    type(t.field_days, "91");
    expect(invalid(t.field_days)).toBe("true");
    type(t.field_days, "90");
    fireEvent.click(screen.getAllByText(t.signer_pn_add)[0] as HTMLElement);
    type(nth(t.signer_pn_label, 1), "19500118-2047");
    expect(screen.getByText(t.signer_pn_invalid)).toBeTruthy();
    expect(
      (screen.getByRole("button", { name: t.send }) as HTMLButtonElement)
        .disabled,
    ).toBe(true);
    type(nth(t.signer_pn_label, 1), "");
    await click(t.send);
    expect(
      JSON.parse(posts()[0]?.[1].body).signers.map(
        (s: { personal_number: string | null }) => s.personal_number,
      ),
    ).toEqual([null, null]);
  });

  it("puts a picked member in the empty row, with the address fixed and offered once", async () => {
    members = [
      { user_id: "u1", email: "jag@example.se", is_current_user: true },
      { user_id: "u2", email: "bo@example.se" },
      { user_id: "u3", email: "" },
    ];
    await show();
    await click("jag@example.se (du)");
    const email = screen.getByLabelText(
      nth(t.signer_email_label, 1),
    ) as HTMLInputElement;
    expect(email.value).toBe("jag@example.se");
    expect(email.readOnly).toBe(true);
    expect(screen.queryByLabelText(nth(t.signer_name_label, 2))).toBeNull();
    expect(screen.queryByText("jag@example.se (du)")).toBeNull();
    expect(screen.getByText("bo@example.se")).toBeTruthy();
    for (let i = 0; i < 4; i++) await click(t.signer_add_other);
    // Five signers at most.
    expect(
      screen.queryByRole("button", { name: t.signer_add_other }),
    ).toBeNull();
    expect(screen.getByLabelText(nth(t.signer_name_label, 5))).toBeTruthy();
    await click(nth(t.signer_remove, 1));
    expect(screen.getByText("jag@example.se (du)")).toBeTruthy();
  });

  it("says who got a mail and gives the link of whoever did not", async () => {
    const url = "https://app.example/signera/tok";
    answer = () =>
      json({
        data: {
          title: "Protokoll",
          signers: [
            signer({ email: "anna@example.se", email_sent: true }),
            signer({ signer_id: "s2", name: "Bo", email: "bo@x.se", url }),
            signer({ signer_id: "s3", name: "Cy", url: `${url}3` }),
          ],
        },
      });
    const writeText = vi.fn().mockResolvedValueOnce(undefined);
    vi.stubGlobal("navigator", { clipboard: { writeText } });
    await show();
    type(nth(t.signer_name_label, 1), "Anna");
    await click(t.send);
    const text = document.body.textContent;
    expect(text).toContain("Anna fick ett mejl till anna@example.se");
    expect(text).toContain(`Bo ${t.created_mail_failed}`);
    expect(text).toContain(`Cy ${t.created_no_email}`);
    expect(screen.queryByLabelText("Länk till Anna")).toBeNull();
    expect(
      (screen.getByLabelText("Länk till Bo") as HTMLInputElement).value,
    ).toBe(url);
    const copy = screen.getAllByRole("button", { name: t.copy_link });
    await act(async () => {
      fireEvent.click(copy[0] as HTMLElement);
    });
    expect(writeText).toHaveBeenCalledWith(url);
    expect(toast).toHaveBeenLastCalledWith({ title: t.link_copied });
    writeText.mockRejectedValueOnce(new Error("denied"));
    await act(async () => {
      fireEvent.click(copy[1] as HTMLElement);
    });
    expect(toast).toHaveBeenLastCalledWith({
      title: t.link_copy_failed,
      variant: "destructive",
    });
    vi.unstubAllGlobals();
    // The dialog's own cross is named Stäng too.
    fireEvent.click(
      screen.getAllByRole("button", { name: t.close })[0] as HTMLElement,
    );
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  it("keeps the form with the server's refusal", async () => {
    answer = () =>
      json(
        { error: { code: "X", message: "PDF:en saknas.", message_en: "" } },
        404,
      );
    await show();
    type(nth(t.signer_name_label, 1), "Anna");
    await click(t.send);
    expect(screen.getByText("PDF:en saknas.")).toBeTruthy();
    expect(onCreated).not.toHaveBeenCalled();
  });

  it("asks for more signings when the month's are used", async () => {
    answer = () =>
      json(
        {
          error: {
            code: "USAGE_LIMIT_REACHED",
            message: "Slut.",
            message_en: "Out.",
            details: { included: 5, unit_price_ore: 1900 },
          },
        },
        402,
      );
    await show();
    type(nth(t.signer_name_label, 1), "Anna");
    await click(t.send);
    expect(document.body.textContent).toContain(
      `${sv.settings_billing.usage_kind_signing}: de 5 som ingår är använda`,
    );
    expect(screen.queryByText("Slut.")).toBeNull();
  });
});

describe("the sender's calls", () => {
  it("filters the list by document, version and status", async () => {
    answer = () => json({ data: [] });
    await listSigningRequests();
    await listSigningRequests({
      documentId: "d 1",
      annualReportVersionId: "v1",
      status: "open",
    });
    expect(apiFetch.mock.calls.map(([url]) => url)).toEqual([
      "/signing-requests",
      "/signing-requests?document_id=d+1&annual_report_version_id=v1&status=open",
    ]);
  });

  it("reminds one signer", async () => {
    answer = () => json({ data: { email_sent: true } });
    await remindSigner("r1", "s1");
    expect(apiFetch.mock.calls[0]?.[0]).toBe(
      "/signing-requests/r1/signers/s1/remind",
    );
    expect(apiFetch.mock.calls[0]?.[1].method).toBe("POST");
  });
});
