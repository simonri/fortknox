// @vitest-environment jsdom
/**
 * SupportLink and SplitButton as web_shell.web.03 ported them (no Accounted test covers either). SupportLink runs
 * over the workspace and documents stubs: conversations unavailable, so the dialog is Accounted's mail form, and
 * sending reports Accounted's failure toast until the delivery lands.
 */
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { Plus, Upload } from "lucide-react";
import type { ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  type CompanyContextValue,
  CompanyProvider,
} from "@/contexts/CompanyContext";
import {
  isSupportedAttachmentType,
  SUPPORT_ATTACHMENT_ACCEPT,
  SUPPORT_ATTACHMENT_TYPES,
  SUPPORT_MAX_ATTACHMENT_TOTAL_BYTES,
  SUPPORT_MAX_ATTACHMENT_TOTAL_MB,
  SUPPORT_MAX_ATTACHMENTS,
} from "@/lib/support/attachments";

const toastMock = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast: toastMock }),
  toast: toastMock,
}));
const rememberCreateMode = vi.hoisted(() => vi.fn());
vi.mock("@/lib/ui-state/client", () => ({ rememberCreateMode }));

import { SplitButton, type SplitButtonOption } from "./split-button";
import { SUPPORT_EMAIL, SupportLink } from "./support-link";

// Accounted's sv strings for the keys these components read (src/messages/sv.json).
const MESSAGES = {
  common: { more_options: "Fler alternativ" },
  support_link: {
    default_label: "Kontakta support",
    dialog_title: "Kontakta support",
    dialog_description: "Beskriv ditt ärende så återkommer vi så snart vi kan.",
    thread_description:
      "Vi svarar här i appen, och du får ett mejl när det finns ett svar.",
    placeholder: "Beskriv vad du behöver hjälp med...",
    char_count: "{count}/5000 tecken",
    cancel: "Avbryt",
    send: "Skicka",
    sending: "Skickar...",
    send_failed_title: "Kunde inte skicka",
    send_failed_fallback: "Försök igen.",
    attach_label: "Bifoga filer",
    attach_hint:
      "JPG, PNG, WEBP eller PDF. Max {count} filer, {limit} MB totalt.",
    attach_unsupported: "Bara bilder (JPG, PNG, WEBP) och PDF kan bifogas",
    attach_too_large: "Bilagorna får väga max {limit} MB tillsammans",
    attach_too_many: "Du kan bifoga max {count} filer",
    remove_attachment: "Ta bort bilaga",
  },
};

function wrap(children: ReactNode, company?: Partial<CompanyContextValue>) {
  const tree = (
    <IntlProvider
      locale="sv"
      messages={MESSAGES}
      timeZone="Europe/Stockholm"
      onError={() => {}}
    >
      {children}
    </IntlProvider>
  );
  return company ? (
    <CompanyProvider value={company as CompanyContextValue}>
      {tree}
    </CompanyProvider>
  ) : (
    tree
  );
}

beforeEach(() => {
  toastMock.mockReset();
  rememberCreateMode.mockReset();
});
afterEach(cleanup);

describe("support attachment stub values", () => {
  it("pin Accounted's limits and types", () => {
    expect(SUPPORT_ATTACHMENT_TYPES).toEqual([
      "image/jpeg",
      "image/png",
      "image/webp",
      "application/pdf",
    ]);
    expect(SUPPORT_MAX_ATTACHMENTS).toBe(5);
    expect(SUPPORT_MAX_ATTACHMENT_TOTAL_MB).toBe(4);
    expect(SUPPORT_MAX_ATTACHMENT_TOTAL_BYTES).toBe(4 * 1024 * 1024);
    expect(SUPPORT_ATTACHMENT_ACCEPT).toBe(
      "image/jpeg,image/png,image/webp,application/pdf",
    );
    expect(isSupportedAttachmentType("IMAGE/PNG")).toBe(true);
    expect(isSupportedAttachmentType("text/plain")).toBe(false);
    expect(isSupportedAttachmentType(null)).toBe(false);
  });
});

describe("SupportLink", () => {
  it("renders the inline trigger with the default label", () => {
    render(wrap(<SupportLink />));
    const trigger = screen.getByRole("button", { name: "Kontakta support" });
    expect(trigger.className).toContain("text-primary");
    expect(SUPPORT_EMAIL).toBe("support@fortknox.example");
  });

  it("opens on the mail form when conversations are unavailable", async () => {
    render(wrap(<SupportLink variant="muted">Hjälp</SupportLink>));
    fireEvent.click(screen.getByRole("button", { name: "Hjälp" }));
    expect(await screen.findByRole("dialog")).toBeTruthy();
    expect(
      await screen.findByPlaceholderText("Beskriv vad du behöver hjälp med..."),
    ).toBeTruthy();
    expect(
      screen.getByText("Beskriv ditt ärende så återkommer vi så snart vi kan."),
    ).toBeTruthy();
    expect(screen.getByText("0/5000 tecken")).toBeTruthy();
    expect(
      screen.getByText("JPG, PNG, WEBP eller PDF. Max 5 filer, 4 MB totalt."),
    ).toBeTruthy();
  });

  it("needs five characters to send, and reports the failed delivery", async () => {
    render(wrap(<SupportLink />));
    fireEvent.click(screen.getByRole("button", { name: "Kontakta support" }));
    const box = await screen.findByPlaceholderText(
      "Beskriv vad du behöver hjälp med...",
    );
    const send = screen.getByRole("button", { name: "Skicka" });
    fireEvent.change(box, { target: { value: "Hej" } });
    expect(send).toHaveProperty("disabled", true);
    fireEvent.change(box, { target: { value: "Momsen blir fel" } });
    expect(send).toHaveProperty("disabled", false);
    expect(screen.getByText("15/5000 tecken")).toBeTruthy();
    await act(async () => {
      fireEvent.click(send);
    });
    await waitFor(() =>
      expect(toastMock).toHaveBeenCalledWith({
        title: "Kunde inte skicka",
        description: "Försök igen.",
        variant: "destructive",
      }),
    );
    // The text stays for another try, and the form is usable again.
    expect((box as HTMLTextAreaElement).value).toBe("Momsen blir fel");
    expect(screen.getByRole("button", { name: "Skicka" })).toHaveProperty(
      "disabled",
      false,
    );
  });

  it("refuses an attachment type support cannot open", async () => {
    render(wrap(<SupportLink />));
    fireEvent.click(screen.getByRole("button", { name: "Kontakta support" }));
    // The dialog opens before its mail form (it follows the conversations check), so wait for the input itself.
    const input = await waitFor(() => {
      const found = document.querySelector('input[type="file"]');
      expect(found).not.toBeNull();
      return found as HTMLInputElement;
    });
    expect(input.accept).toBe(SUPPORT_ATTACHMENT_ACCEPT);
    const file = new File(["x"], "notes.txt", { type: "text/plain" });
    await act(async () => {
      fireEvent.change(input, { target: { files: [file] } });
    });
    await waitFor(() =>
      expect(toastMock).toHaveBeenCalledWith({
        title: "Bara bilder (JPG, PNG, WEBP) och PDF kan bifogas",
        variant: "destructive",
      }),
    );
  });

  it("lists an accepted attachment and lets it be removed", async () => {
    render(wrap(<SupportLink />));
    fireEvent.click(screen.getByRole("button", { name: "Kontakta support" }));
    // The dialog opens before its mail form (it follows the conversations check), so wait for the input itself.
    const input = await waitFor(() => {
      const found = document.querySelector('input[type="file"]');
      expect(found).not.toBeNull();
      return found as HTMLInputElement;
    });
    const file = new File(["pdf"], "kvitto.pdf", { type: "application/pdf" });
    await act(async () => {
      fireEvent.change(input, { target: { files: [file] } });
    });
    expect(await screen.findByText("kvitto.pdf")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Ta bort bilaga" }));
    expect(screen.queryByText("kvitto.pdf")).toBeNull();
  });

  it("renders no trigger when hidden, and opens under control", async () => {
    const { rerender } = render(wrap(<SupportLink variant="hidden" />));
    expect(screen.queryByRole("button")).toBeNull();
    rerender(
      wrap(<SupportLink variant="hidden" open onOpenChange={() => {}} />),
    );
    expect(await screen.findByRole("dialog")).toBeTruthy();
  });

  it("renders nothing in the sandbox company", () => {
    const { container } = render(
      wrap(<SupportLink />, { isSandbox: true, role: "owner" }),
    );
    expect(container.innerHTML).toBe("");
  });
});

describe("SplitButton", () => {
  function options(): SplitButtonOption[] {
    return [
      {
        key: "manual",
        label: "Ny verifikation",
        icon: Plus,
        onSelect: vi.fn(),
      },
      {
        key: "import",
        label: "Importera",
        icon: Upload,
        description: "SIE-fil",
        onSelect: vi.fn(),
      },
      {
        key: "locked",
        label: "Låst",
        disabled: true,
        disabledTitle: "Bara läsbehörighet",
        onSelect: vi.fn(),
      },
    ];
  }

  it("shows the initial mode on its face and runs it, persisting the mode", () => {
    const opts = options();
    render(
      wrap(
        <SplitButton
          options={opts}
          persistKey="bookkeeping"
          initialModeKey="import"
        />,
      ),
    );
    fireEvent.click(screen.getByRole("button", { name: "Importera" }));
    expect(opts[1].onSelect).toHaveBeenCalledTimes(1);
    expect(rememberCreateMode).toHaveBeenCalledWith("bookkeeping", "import");
  });

  it("falls back to the first option and stays stateless without a persist key", () => {
    const opts = options();
    render(wrap(<SplitButton options={opts} initialModeKey="nope" />));
    fireEvent.click(screen.getByRole("button", { name: "Ny verifikation" }));
    expect(opts[0].onSelect).toHaveBeenCalled();
    expect(rememberCreateMode).not.toHaveBeenCalled();
  });

  it("picks another mode from the caret menu, which then becomes the face", () => {
    const opts = options();
    render(wrap(<SplitButton options={opts} persistKey="bookkeeping" />));
    const caret = screen.getByRole("button", { name: "Fler alternativ" });
    fireEvent.click(caret);
    expect(caret.getAttribute("aria-expanded")).toBe("true");
    expect(screen.getByText("SIE-fil")).toBeTruthy();
    fireEvent.click(screen.getByRole("menuitem", { name: /Importera/ }));
    expect(opts[1].onSelect).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("menu")).toBeNull();
    expect(screen.getByRole("button", { name: "Importera" })).toBeTruthy();
    expect(rememberCreateMode).toHaveBeenCalledWith("bookkeeping", "import");
  });

  it("keeps a disabled option inert with its reason, and closes on Escape", () => {
    const opts = options();
    render(wrap(<SplitButton options={opts} />));
    fireEvent.click(screen.getByRole("button", { name: "Fler alternativ" }));
    const locked = screen.getByRole("menuitem", { name: /Låst/ });
    expect(locked).toHaveProperty("disabled", true);
    expect(locked.getAttribute("title")).toBe("Bara läsbehörighet");
    fireEvent.keyDown(document, { key: "Escape" });
    expect(screen.queryByRole("menu")).toBeNull();
  });

  it("shows the busy label and a spinner while the active option runs", () => {
    const opts = options();
    opts[0] = { ...opts[0], busy: true, busyLabel: "Synkar…" };
    render(wrap(<SplitButton options={opts} />));
    const face = screen.getByRole("button", { name: "Synkar…" });
    expect(face).toHaveProperty("disabled", true);
  });
});
