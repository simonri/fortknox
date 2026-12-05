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
import {
  PeppolReceiveSettings,
  type PeppolSettingsPayload,
} from "@/components/settings/PeppolReceiveSettings";
import {
  buildDisplay,
  normalize,
  ReminderEmailTextsSettings,
  toOverrides,
} from "@/components/settings/ReminderEmailTextsSettings";
import { SecuritySettings } from "@/components/settings/SecuritySettings";
import { SettingsHotkey } from "@/components/settings/SettingsHotkey";
import {
  type CompanyContextValue,
  CompanyProvider,
} from "@/contexts/CompanyContext";
import { REMINDER_EMAIL_DEFAULT_TEXTS } from "@/lib/email/reminder-templates";
import { getErrorEntry } from "@/lib/errors/structured-errors";
import sv from "@/messages/sv.json";
import type { CompanySettings } from "@/types";

/**
 * Fortknox-only cases (Accounted had no test for these tenancy.web.05 components): the ⌘, hotkey, the reminder
 * texts editor's override diff and queued saves, the Peppol section's states (with Accounted's always-enabled
 * controls for a viewer pinned), and the security group's password flow over POST /account/password while the
 * factor read is auth's stub.
 */

const toastMock = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast: toastMock }),
  toast: toastMock,
}));
const pushMock = vi.hoisted(() => vi.fn());
vi.mock("@/lib/navigation/app-router", () => ({
  useAppRouter: () => ({ push: pushMock, replace: vi.fn(), refresh: vi.fn() }),
}));
const historyPushMock = vi.hoisted(() => vi.fn());
vi.mock("@tanstack/react-router", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@tanstack/react-router")>()),
  useRouter: () => ({ history: { push: historyPushMock } }),
}));

const COMPANY: CompanyContextValue = {
  company: { id: "c1", name: "Acme AB", entity_type: "aktiebolag" },
  role: "owner",
  companies: [],
  isTeamMember: false,
  team: null,
  isSandbox: false,
  capabilities: [],
  assistantAvailable: true,
  trialEndsAt: null,
  entitlementState: "paid",
  trialExpiredAt: null,
};

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

interface Call {
  method: string;
  path: string;
  body: unknown;
}
const calls: Call[] = [];
let respond: (call: Call) => Response = () => json({ data: null });

beforeEach(() => {
  calls.length = 0;
  toastMock.mockReset();
  pushMock.mockReset();
  historyPushMock.mockReset();
  respond = () => json({ data: null });
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      // apiFetch hands fetch a Request (method and body on it).
      const request = new Request(
        input instanceof Request ? input : String(input),
        init,
      );
      const text = await request.text();
      const call = {
        method: request.method,
        path: new URL(request.url).pathname,
        body: text ? JSON.parse(text) : undefined,
      };
      calls.push(call);
      return respond(call);
    }),
  );
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

async function settle() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
}

async function renderWith(node: ReactNode, company = COMPANY) {
  render(
    <IntlProvider locale="sv" messages={sv} onError={() => {}}>
      <CompanyProvider value={company}>{node}</CompanyProvider>
    </IntlProvider>,
  );
  await settle();
}

describe("SettingsHotkey", () => {
  it("opens /settings on Ctrl+, and ⌘, and ignores a plain comma", async () => {
    await renderWith(<SettingsHotkey />);
    fireEvent.keyDown(document, { key: ",", ctrlKey: true });
    fireEvent.keyDown(document, { key: ",", metaKey: true });
    fireEvent.keyDown(document, { key: "," });
    expect(historyPushMock.mock.calls).toEqual([["/settings"], ["/settings"]]);
  });
});

describe("ReminderEmailTextsSettings", () => {
  const settings = {
    reminder_text_overrides: { level_2: { subject: "Egen rubrik" } },
  } as unknown as CompanySettings;

  it("stores only fields that differ from the standard text, and null for none", () => {
    const display = buildDisplay(settings.reminder_text_overrides);
    expect(display.level_1.subject).toBe(
      REMINDER_EMAIL_DEFAULT_TEXTS.level_1.subject,
    );
    expect(display.level_2.subject).toBe("Egen rubrik");
    expect(toOverrides(display)).toEqual({
      level_2: { subject: "Egen rubrik" },
    });
    const cleared = normalize({
      ...display,
      level_2: { ...display.level_2, subject: "  " },
    });
    expect(cleared.level_2.subject).toBe(
      REMINDER_EMAIL_DEFAULT_TEXTS.level_2.subject,
    );
    expect(toOverrides(cleared)).toBeNull();
  });

  it("skips a blur without edits and PUTs the whole object after an edit", async () => {
    const onUpdate = vi.fn();
    respond = () => json({ data: {} });
    await renderWith(
      <ReminderEmailTextsSettings settings={settings} onUpdate={onUpdate} />,
    );
    const subject = screen.getByLabelText(
      sv.settings_reminder_texts.subject_label,
    );
    fireEvent.blur(subject);
    await settle();
    expect(calls).toEqual([]);

    fireEvent.change(subject, {
      target: { value: "Påminnelse {fakturanummer}" },
    });
    fireEvent.blur(subject);
    await settle();
    expect(calls).toEqual([
      {
        method: "PUT",
        path: "/settings",
        body: {
          reminder_text_overrides: {
            level_1: { subject: "Påminnelse {fakturanummer}" },
            level_2: { subject: "Egen rubrik" },
          },
        },
      },
    ]);
    expect(onUpdate).toHaveBeenCalledWith({
      reminder_text_overrides: {
        level_1: { subject: "Påminnelse {fakturanummer}" },
        level_2: { subject: "Egen rubrik" },
      },
    });
  });

  it("toasts a failed save and retries the same object on the next blur", async () => {
    respond = () => json({ error: "nope" }, 500);
    await renderWith(
      <ReminderEmailTextsSettings settings={settings} onUpdate={vi.fn()} />,
    );
    const subject = screen.getByLabelText(
      sv.settings_reminder_texts.subject_label,
    );
    fireEvent.change(subject, { target: { value: "Ny" } });
    fireEvent.blur(subject);
    await settle();
    expect(toastMock).toHaveBeenCalledWith({
      title: sv.settings_reminder_texts.toast_save_failed,
      variant: "destructive",
    });
    fireEvent.blur(subject);
    await settle();
    expect(calls.map((c) => c.method)).toEqual(["PUT", "PUT"]);
  });
});

function peppol(
  overrides: Partial<PeppolSettingsPayload> = {},
): PeppolSettingsPayload {
  return {
    transport: { available: true },
    receiving_supported: true,
    access: {
      status: "none",
      send_enabled: false,
      receive_enabled: false,
      max_sends: null,
      sent_count: 0,
      remaining_sends: null,
    },
    participant: { ok: true, code: null },
    registration: null,
    ...overrides,
  };
}

describe("PeppolReceiveSettings", () => {
  it("says the status could not be read when GET /settings/peppol fails", async () => {
    respond = () => json({ error: "x" }, 500);
    await renderWith(<PeppolReceiveSettings />);
    expect(screen.getByText(sv.settings_peppol.load_failed)).toBeTruthy();
  });

  it("asks for the provider when the transport is unavailable", async () => {
    respond = () => json({ data: peppol({ transport: { available: false } }) });
    await renderWith(<PeppolReceiveSettings />);
    expect(screen.getByText(sv.settings_peppol.provider_required)).toBeTruthy();
    expect(screen.queryByText(sv.settings_peppol.request_button)).toBeNull();
  });

  it("posts the access request with wants_receiving and keeps the controls enabled for a viewer, as Accounted did", async () => {
    respond = (call) =>
      call.method === "POST"
        ? json({ data: { access: {} } }, 201)
        : json({ data: peppol() });
    await renderWith(<PeppolReceiveSettings />, { ...COMPANY, role: "viewer" });
    const button = screen.getByText(
      sv.settings_peppol.request_button,
    ) as HTMLButtonElement;
    const checkbox = screen.getByRole("checkbox") as HTMLInputElement;
    // useCanWrite() bound as an object: `!canWrite` is never true (FOLLOWUPS tenancy.web.05).
    expect(button.disabled).toBe(false);
    expect(checkbox.disabled).toBe(false);
    fireEvent.click(checkbox);
    fireEvent.click(button);
    await settle();
    expect(calls.find((c) => c.method === "POST")).toEqual({
      method: "POST",
      path: "/settings/peppol/access",
      body: { wants_receiving: true },
    });
    expect(toastMock).toHaveBeenCalledWith({
      title: sv.settings_peppol.request_sent_title,
      description: sv.settings_peppol.request_sent_description,
    });
  });

  // The catalogs are at f55bc8614 (web_shell.delta.04/.05), whose sends line reads "... använda denna månad"; this
  // case follows at tenancy.delta.04 (PeppolReceiveSettings) and must pass, unmarked, once that closes.
  it.fails("shows the registration, the sends line and an unknown error code as the generic failure (behind_pin tenancy.delta.04)", async () => {
    respond = () =>
      json({
        data: peppol({
          access: {
            status: "enabled",
            send_enabled: true,
            receive_enabled: true,
            max_sends: 10,
            sent_count: 3,
            remaining_sends: 7,
          },
          registration: {
            participant_scheme: "0007",
            participant_identifier: "5561234567",
            status: "failed",
            registered_at: null,
            last_error_code: "SOMETHING_UNKNOWN",
            stale_pending: false,
            can_retry: true,
            updated_at: "2026-11-16T10:00:00Z",
          },
        }),
      });
    await renderWith(<PeppolReceiveSettings />);
    expect(
      screen.getByText(sv.settings_peppol.access_enabled_receiving),
    ).toBeTruthy();
    expect(screen.getByText("3 av 10 sändningar använda")).toBeTruthy();
    expect(screen.getByText(sv.settings_peppol.status_failed)).toBeTruthy();
    expect(
      screen.getByText(
        getErrorEntry("PEPPOL_REGISTRATION_FAILED")?.message_sv ?? "",
      ),
    ).toBeTruthy();
    expect(screen.getByText(/0007:\s*5561234567/)).toBeTruthy();
    // A failed row's retry repeats the registration: POST.
    respond = (call) =>
      call.method === "POST"
        ? json({ data: { registration: null } }, 201)
        : json({ data: peppol() });
    fireEvent.click(screen.getByText(sv.settings_peppol.retry_button));
    await settle();
    expect(calls.find((c) => c.method === "POST")?.path).toBe(
      "/settings/peppol",
    );
  });
});

describe("SecuritySettings", () => {
  it("settles the MFA row on inactive while the factor read is auth's stub", async () => {
    await renderWith(<SecuritySettings />);
    expect(
      screen.getByText(sv.settings_security.mfa_inactive_title),
    ).toBeTruthy();
    expect(screen.getByText(sv.settings_security.enable_mfa)).toBeTruthy();
    fireEvent.click(screen.getByText(sv.settings_security.enable_mfa));
    expect(pushMock).toHaveBeenCalledWith(
      "/mfa/enroll?returnTo=%2Fsettings%2Faccount",
    );
  });

  function fillPasswords(next: string, confirm: string) {
    fireEvent.change(
      screen.getByLabelText(sv.settings_security.new_password_label),
      { target: { value: next } },
    );
    fireEvent.change(
      screen.getByLabelText(sv.settings_security.confirm_password_label),
      { target: { value: confirm } },
    );
    fireEvent.submit(
      screen
        .getByLabelText(sv.settings_security.new_password_label)
        .closest("form") as HTMLFormElement,
    );
  }

  it("refuses a weak password and a mismatch before calling the API", async () => {
    await renderWith(<SecuritySettings />);
    fillPasswords("password1!", "password1!");
    await settle();
    fillPasswords("Password1!", "Password2!");
    await settle();
    expect(toastMock.mock.calls.map(([arg]) => arg.title)).toEqual([
      sv.settings_security.toast_weak_password_title,
      sv.settings_security.toast_mismatch_title,
    ]);
    expect(calls.filter((c) => c.path === "/account/password")).toEqual([]);
  });

  it("posts the password and steps up through /mfa/verify on GoTrue's AAL2 refusal", async () => {
    respond = (call) =>
      call.path === "/account/password"
        ? json(
            {
              error:
                "AAL2 session is required to update email or password when MFA is enabled",
            },
            400,
          )
        : json({ data: null });
    await renderWith(<SecuritySettings />);
    fillPasswords("Password1!", "Password1!");
    await settle();
    expect(calls.find((c) => c.path === "/account/password")).toEqual({
      method: "POST",
      path: "/account/password",
      body: { password: "Password1!" },
    });
    expect(pushMock).toHaveBeenCalledWith(
      "/mfa/verify?returnTo=%2Fsettings%2Faccount",
    );
  });

  it("toasts success and clears the fields", async () => {
    respond = () => json({ success: true });
    await renderWith(<SecuritySettings />);
    fillPasswords("Password1!", "Password1!");
    await settle();
    expect(toastMock).toHaveBeenCalledWith({
      title: sv.settings_security.toast_password_updated_title,
      description: sv.settings_security.toast_password_updated_description,
    });
    expect(
      (
        screen.getByLabelText(
          sv.settings_security.new_password_label,
        ) as HTMLInputElement
      ).value,
    ).toBe("");
  });
});
