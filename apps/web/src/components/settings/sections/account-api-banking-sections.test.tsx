// @vitest-environment jsdom

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  createMemoryHistory,
  createRootRoute,
  createRouter,
  RouterProvider,
} from "@tanstack/react-router";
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
import { PaletteProvider } from "@/components/providers/PaletteProvider";
import {
  type CompanyContextValue,
  CompanyProvider,
} from "@/contexts/CompanyContext";
import sv from "@/messages/sv.json";
import { AccountSettingsContent } from "./AccountSettingsContent";
import { ApiSettingsContent } from "./ApiSettingsContent";
import { BankingSettingsContent } from "./BankingSettingsContent";

/**
 * Fortknox-only cases (Accounted had no test for these tenancy.web.06 sections): the account section's name, email
 * and language saves over POST /user/profile, /account/email and /user/locale (the email prefilled from GET /auth/me, the name from GET /dashboard/context's user.fullName),
 * the API section's OAuth-clients reveal, and the banking section's ?bank_error= bounce-back (message mapping, the
 * two hints' gating and the param consumed by a replace), with the banking panel itself integrations_core's stub.
 */

// The registry lazy-imports banking's panel, a throwing stub until banking ports it; the section's own behaviour is
// under test here, so the panel stands in as nothing.
vi.mock(
  "@/extensions/general/enable-banking/components/BankingSettingsPanel",
  () => ({ default: () => null }),
);

const toastMock = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast: toastMock }),
  toast: toastMock,
}));
const replaceMock = vi.hoisted(() => vi.fn());
const refreshMock = vi.hoisted(() => vi.fn());
vi.mock("@/lib/navigation/app-router", () => ({
  useAppRouter: () => ({
    push: vi.fn(),
    replace: replaceMock,
    refresh: refreshMock,
  }),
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
let respond: (call: Call) => Response | undefined = () => undefined;

beforeEach(() => {
  calls.length = 0;
  toastMock.mockReset();
  replaceMock.mockReset();
  refreshMock.mockReset();
  respond = () => undefined;
  // InstallAppSection reads display-mode: standalone (jsdom has no matchMedia).
  vi.stubGlobal(
    "matchMedia",
    vi.fn(() => ({
      matches: false,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    })),
  );
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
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
      const answer = respond(call);
      if (answer) return answer;
      if (call.path === "/auth/me")
        return json({
          data: { id: "u1", email: "Anna@Acme.se", new_email: null },
        });
      return json({ data: null });
    }),
  );
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

async function renderAt(node: () => ReactNode, url = "/settings") {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const router = createRouter({
    routeTree: createRootRoute({
      component: () => (
        <QueryClientProvider client={queryClient}>
          <IntlProvider locale="sv" messages={sv} onError={() => {}}>
            <PaletteProvider>
              <CompanyProvider value={COMPANY}>{node()}</CompanyProvider>
            </PaletteProvider>
          </IntlProvider>
        </QueryClientProvider>
      ),
    }),
    history: createMemoryHistory({ initialEntries: [url] }),
  });
  render(<RouterProvider router={router} />);
  await act(() => router.load());
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
}

const posts = () =>
  calls
    .filter((c) => c.method === "POST")
    .map((c) => ({ path: c.path, body: c.body }));

describe("AccountSettingsContent", () => {
  it("prefills the email from GET /auth/me and saves a trimmed name, then refreshes", async () => {
    await renderAt(() => <AccountSettingsContent />);
    expect(
      await screen.findByRole("heading", { name: sv.settings_nav.account }),
    ).toBeTruthy();
    expect(
      (screen.getByLabelText(sv.settings.email_label) as HTMLInputElement)
        .value,
    ).toBe("Anna@Acme.se");
    const name = screen.getByLabelText(
      sv.settings.name_label,
    ) as HTMLInputElement;
    expect(name.value).toBe("");
    const saveName = screen.getAllByRole("button", {
      name: sv.common.save,
    })[0] as HTMLButtonElement;
    expect(saveName.disabled).toBe(true);
    fireEvent.change(name, { target: { value: "  Anna Andersson " } });
    await act(async () => {
      fireEvent.click(saveName);
    });
    expect(posts()).toEqual([
      { path: "/user/profile", body: { full_name: "Anna Andersson" } },
    ]);
    expect(toastMock).toHaveBeenCalledWith({ title: sv.settings.name_saved });
    expect(refreshMock).toHaveBeenCalledTimes(1);
    expect(name.value).toBe("Anna Andersson");
  });

  it("prefills a saved name from GET /dashboard/context's user.fullName and keeps Save off until it changes", async () => {
    respond = (c) =>
      c.path === "/dashboard/context"
        ? json({
            shell: "no_company",
            companyId: null,
            user: {
              id: "u1",
              email: "Anna@Acme.se",
              fullName: "Anna Andersson",
              isAnonymous: false,
            },
          })
        : undefined;
    await renderAt(() => <AccountSettingsContent />);
    const name = screen.getByLabelText(
      sv.settings.name_label,
    ) as HTMLInputElement;
    expect(name.value).toBe("Anna Andersson");
    expect(calls.some((c) => c.path === "/dashboard/context")).toBe(true);
    const saveName = screen.getAllByRole("button", {
      name: sv.common.save,
    })[0] as HTMLButtonElement;
    expect(saveName.disabled).toBe(true);
    fireEvent.change(name, { target: { value: "Anna A" } });
    expect(saveName.disabled).toBe(false);
  });

  it("requests an email change lowercased, shows it pending and offers a resend", async () => {
    respond = (c) =>
      c.path === "/account/email"
        ? json({
            data: { ok: true, pending_email: "ny@acme.se", resent: false },
          })
        : undefined;
    await renderAt(() => <AccountSettingsContent />);
    const email = screen.getByLabelText(
      sv.settings.email_label,
    ) as HTMLInputElement;
    // Same address in another case: unchanged, so Save stays off.
    fireEvent.change(email, { target: { value: "anna@acme.se" } });
    const saveEmail = screen.getAllByRole("button", {
      name: sv.common.save,
    })[1] as HTMLButtonElement;
    expect(saveEmail.disabled).toBe(true);
    fireEvent.change(email, { target: { value: " Ny@Acme.se " } });
    await act(async () => {
      fireEvent.click(saveEmail);
    });
    expect(posts()).toEqual([
      { path: "/account/email", body: { email: "ny@acme.se" } },
    ]);
    expect(toastMock).toHaveBeenCalledWith({
      title: sv.settings.email_change_already_pending,
      description: sv.settings.email_change_requested_help,
    });
    // Pending (the row's help, in a popover, then names it): typing the same address offers a resend.
    fireEvent.change(email, { target: { value: "ny@acme.se" } });
    expect(
      screen.getByRole("button", { name: sv.settings.email_resend }),
    ).toBeTruthy();
  });

  it("shows the API's error for a refused email change", async () => {
    respond = (c) =>
      c.path === "/account/email"
        ? json({ error: "Ogiltig e-postadress" }, 400)
        : undefined;
    await renderAt(() => <AccountSettingsContent />);
    fireEvent.change(screen.getByLabelText(sv.settings.email_label), {
      target: { value: "x@y.se" },
    });
    await act(async () => {
      fireEvent.click(
        screen.getAllByRole("button", { name: sv.common.save })[1],
      );
    });
    expect(toastMock).toHaveBeenCalledWith(
      expect.objectContaining({
        title: sv.settings.email_change_failed,
        variant: "destructive",
      }),
    );
  });

  it("saves the language over POST /user/locale and ignores the active one", async () => {
    await renderAt(() => <AccountSettingsContent />);
    const group = screen.getByRole("group", {
      name: sv.settings.section_language,
    });
    await act(async () => {
      fireEvent.click(
        screen.getByRole("button", { name: sv.common.language_swedish }),
      );
    });
    expect(posts()).toEqual([]);
    await act(async () => {
      fireEvent.click(
        screen.getByRole("button", { name: sv.common.language_english }),
      );
    });
    expect(group).toBeTruthy();
    expect(posts()).toEqual([{ path: "/user/locale", body: { locale: "en" } }]);
    expect(toastMock).toHaveBeenCalledWith({
      title: sv.settings.language_saved,
    });
    expect(refreshMock).toHaveBeenCalledTimes(1);
  });

  it("leaves the email row disabled when there is no signed-in user", async () => {
    respond = (c) => (c.path === "/auth/me" ? json({}, 401) : undefined);
    await renderAt(() => <AccountSettingsContent />);
    expect(
      (screen.getByLabelText(sv.settings.email_label) as HTMLInputElement)
        .disabled,
    ).toBe(true);
    expect(
      (screen.getByLabelText(sv.settings.name_label) as HTMLInputElement)
        .disabled,
    ).toBe(false);
  });
});

describe("ApiSettingsContent", () => {
  it("reveals the OAuth clients under the developer group", async () => {
    await renderAt(() => <ApiSettingsContent />);
    expect(calls.some((c) => c.path === "/settings/api-keys")).toBe(true);
    const toggle = screen.getByRole("button", {
      name: sv.settings_api_keys.oauth_clients_toggle,
    });
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    fireEvent.click(toggle);
    expect(toggle.getAttribute("aria-expanded")).toBe("true");
  });
});

describe("BankingSettingsContent", () => {
  async function bounce(params: Record<string, string>) {
    await renderAt(
      () => <BankingSettingsContent />,
      `/settings/banking?${new URLSearchParams(params)}`,
    );
  }

  it("renders the banking panel stub (no empty state) without an error param", async () => {
    await renderAt(() => <BankingSettingsContent />, "/settings/banking");
    expect(
      screen.getByRole("heading", { name: sv.settings_nav.banking }),
    ).toBeTruthy();
    expect(screen.queryByText(sv.settings_banking.not_enabled_title)).toBe(
      null,
    );
    expect(screen.queryByRole("alert")).toBe(null);
    expect(replaceMock).not.toHaveBeenCalled();
  });

  it("maps a bare server_error to the human message and shows the Handelsbanken fullmakt steps", async () => {
    await bounce({
      bank_error: "server_error",
      bank_error_code: "server_error",
      bank_name: "Handelsbanken",
      psu_type: "business",
    });
    expect(toastMock).toHaveBeenCalledWith({
      title: sv.settings_banking.connect_failed_title,
      description: sv.settings_banking.bank_server_error,
      variant: "destructive",
    });
    const alert = screen.getByRole("alert");
    expect(alert.textContent).toContain(sv.settings_banking.bank_server_error);
    expect(alert.textContent).toContain(
      sv.settings_banking.hb_business_poa_hint,
    );
    expect(alert.textContent).not.toContain("nekade åtkomst");
    expect(replaceMock).toHaveBeenCalledWith("/settings/banking");
  });

  it("shows the Handelsbanken steps for invalid_credentials and the access-denied hint only for cancelled/other", async () => {
    await bounce({
      bank_error: "Invalid%20credentials",
      bank_error_code: "access_denied",
      bank_error_reason: "invalid_credentials",
      bank_name: "Handelsbanken",
      psu_type: "business",
    });
    let alert = screen.getByRole("alert");
    expect(alert.textContent).toContain("Invalid credentials");
    expect(alert.textContent).toContain(
      sv.settings_banking.hb_business_poa_hint,
    );
    expect(alert.textContent).not.toContain("nekade åtkomst");
    cleanup();

    await bounce({
      bank_error: "access_denied",
      bank_error_code: "access_denied",
      bank_error_reason: "cancelled",
      bank_name: "SEB",
      psu_type: "business",
    });
    alert = screen.getByRole("alert");
    expect(alert.textContent).toContain(
      sv.settings_banking.access_denied_hint.replace("{bankName}", "SEB"),
    );
    expect(alert.textContent).not.toContain(
      sv.settings_banking.hb_business_poa_hint,
    );
    cleanup();

    await bounce({
      bank_error: "access_denied",
      bank_error_code: "access_denied",
      bank_error_reason: "cancelled",
      bank_name: "SEB",
      psu_type: "personal",
    });
    expect(screen.getByRole("alert").textContent).not.toContain(
      "nekade åtkomst",
    );
  });

  it("dismisses the warning", async () => {
    await bounce({ bank_error: "Nope", bank_name: "SEB" });
    expect(screen.getByRole("alert")).toBeTruthy();
    fireEvent.click(
      screen.getByRole("button", { name: sv.settings_banking.dismiss_aria }),
    );
    expect(screen.queryByRole("alert")).toBe(null);
  });
});
