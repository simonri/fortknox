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
import { SettingsProvider } from "@/components/settings/useSettings";
import {
  type CompanyContextValue,
  CompanyProvider,
} from "@/contexts/CompanyContext";
import sv from "@/messages/sv.json";
import { BillingSettingsContent } from "./BillingSettingsContent";
import { MailSettingsContent } from "./MailSettingsContent";
import { PeppolSettingsContent } from "./PeppolSettingsContent";
import { SecuritySettingsContent } from "./SecuritySettingsContent";
import { SendingSettingsContent } from "./SendingSettingsContent";
import { WhatsAppSettingsContent } from "./WhatsAppSettingsContent";

/**
 * Fortknox-only cases (Accounted had no test for these tenancy.web.07 sections): the billing section's read of
 * GET /billing/status (failed reads never fabricate a view, the covered and expired-trial states) and its receipts
 * tab mounting once, the Gmail section's ?mail= callback (toast, URL replaced, the notice handed to the panel), the
 * security section's sign-out and sandbox gate, the sending section's reminder-day defaults, and the three
 * Kopplingar sections' headers. The panels other modules own are mocked.
 */

const toastMock = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast: toastMock }),
  toast: toastMock,
}));
const replaceMock = vi.hoisted(() => vi.fn());
vi.mock("@/lib/navigation/app-router", () => ({
  useAppRouter: () => ({
    push: vi.fn(),
    replace: replaceMock,
    refresh: vi.fn(),
  }),
}));
const remindersSending = vi.hoisted(() => ({ on: true }));
vi.mock("@/lib/invoices/reminders-enabled", () => ({
  get REMINDERS_SENDING_ENABLED() {
    return remindersSending.on;
  },
}));
const mailNotice = vi.hoisted(() => ({ value: undefined as unknown }));
vi.mock("@/components/extensions/general/MailConnectionsPanel", () => ({
  MailConnectionsPanel: ({ notice }: { notice: unknown }) => {
    mailNotice.value = notice;
    return <div data-testid="mail-panel" />;
  },
  MailAccessFacts: () => null,
}));
const logoutMock = vi.hoisted(() => vi.fn());
vi.mock("@/providers/auth", () => ({
  useAuth: () => ({ user: { sub: "u1", email: null }, logout: logoutMock }),
}));
const resetMock = vi.hoisted(() => vi.fn());
vi.mock("@/lib/analytics/reset", () => ({
  resetAnalyticsIdentity: resetMock,
}));
vi.mock("@/components/settings/SecuritySettings", () => ({
  SecuritySettings: () => <div data-testid="security-settings" />,
}));
vi.mock("@/components/settings/AccountDangerZone", () => ({
  AccountDangerZone: () => <div data-testid="danger-zone" />,
}));
vi.mock("@/components/settings/PeppolReceiveSettings", () => ({
  PeppolReceiveSettings: () => <div data-testid="peppol-receive" />,
}));
vi.mock("@/components/settings/ConnectorSettingsSection", () => ({
  ConnectorSettingsSection: () => null,
}));
vi.mock("@/components/settings/InvoiceSenderDomainSettings", () => ({
  InvoiceSenderDomainSettings: () => null,
}));
vi.mock("@/components/settings/InvoiceEmailRecipientsSettings", () => ({
  InvoiceEmailRecipientsSettings: () => null,
}));
vi.mock("@/components/settings/InvoiceEmailTextsSettings", () => ({
  InvoiceEmailTextsSettings: () => null,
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

let settings: Record<string, unknown> = {};

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

interface Call {
  method: string;
  path: string;
  search: string;
  body: unknown;
}
const calls: Call[] = [];
let respond: (call: Call) => Response | undefined = () => undefined;

beforeEach(() => {
  calls.length = 0;
  toastMock.mockReset();
  replaceMock.mockReset();
  logoutMock.mockReset();
  resetMock.mockReset();
  mailNotice.value = undefined;
  respond = () => undefined;
  // The reminder form's Switch measures itself (jsdom has no ResizeObserver).
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      unobserve() {}
      disconnect() {}
    },
  );
  settings = {
    id: "s1",
    company_id: "c1",
    company_name: "Acme AB",
    is_sandbox: false,
    send_invoice_reminders: true,
    reminder_days_level_1: 10,
    reminder_days_level_2: 20,
    reminder_days_level_3: 40,
  };
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const request = new Request(
        input instanceof Request ? input : String(input),
        init,
      );
      const text = await request.text();
      const url = new URL(request.url);
      const call = {
        method: request.method,
        path: url.pathname,
        search: url.search,
        body: text ? JSON.parse(text) : undefined,
      };
      calls.push(call);
      const answer = respond(call);
      if (answer) return answer;
      if (call.path === "/settings" && call.method === "GET")
        return json({ data: settings });
      if (call.path === "/settings" && call.method === "PUT")
        return json({ data: { ...settings, ...(call.body as object) } });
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
            <CompanyProvider value={COMPANY}>
              <SettingsProvider>{node()}</SettingsProvider>
            </CompanyProvider>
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

const billing = sv.settings_billing;

function status(body: unknown, code = 200) {
  respond = (c) =>
    c.path === "/billing/status" ? json(body, code) : undefined;
}

describe("BillingSettingsContent", () => {
  it("shows the load failure with a retry when GET /billing/status is not there, and retries", async () => {
    status({ error: "Not found" }, 404);
    await renderAt(() => <BillingSettingsContent />);
    expect(await screen.findByText(billing.load_failed)).toBeTruthy();
    expect(screen.queryByRole("tab", { name: billing.tab_plan })).toBeNull();
    const before = calls.filter((c) => c.path === "/billing/status").length;
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: billing.load_retry }));
    });
    expect(calls.filter((c) => c.path === "/billing/status").length).toBe(
      before + 1,
    );
  });

  it("states the session problem without a retry on a 401", async () => {
    status({ error: "Unauthorized" }, 401);
    await renderAt(() => <BillingSettingsContent />);
    const line = await screen.findByText((text) =>
      text.startsWith(`${billing.load_failed} `),
    );
    expect(line.textContent?.length).toBeGreaterThan(
      billing.load_failed.length + 1,
    );
    expect(
      screen.queryByRole("button", { name: billing.load_retry }),
    ).toBeNull();
  });

  it("treats a 200 without the isPaying/configured booleans as a failed read", async () => {
    status({ isPaying: "yes", configured: true });
    await renderAt(() => <BillingSettingsContent />);
    expect(await screen.findByText(billing.load_failed)).toBeTruthy();
    expect(screen.queryByRole("tab", { name: billing.tab_plan })).toBeNull();
  });

  it("shows a paying company its plan as one row, the cards behind Jämför planer", async () => {
    status({ isPaying: true, configured: true, subscriptionPlan: "monthly" });
    await renderAt(() => <BillingSettingsContent />);
    expect(await screen.findByText(billing.compare_plans)).toBeTruthy();
    expect(screen.queryByText(billing.your_plan)).toBeNull();
    fireEvent.click(screen.getByText(billing.compare_plans));
    expect(await screen.findByText(billing.your_plan)).toBeTruthy();
    expect(screen.queryByText(billing.trial_ended)).toBeNull();
  });

  it("says the byrå manages billing under a team agreement", async () => {
    status({
      isPaying: false,
      configured: true,
      teamAgreement: { teamName: "Byrå AB" },
    });
    await renderAt(() => <BillingSettingsContent />);
    expect(await screen.findByText("Hanteras av Byrå AB.")).toBeTruthy();
    expect(screen.getByText(billing.your_plan)).toBeTruthy();
  });

  it("flags an expired trial on the sell view", async () => {
    status({
      isPaying: false,
      configured: true,
      trialEndsAt: "2020-01-01T00:00:00Z",
    });
    await renderAt(() => <BillingSettingsContent />);
    expect(await screen.findByText(billing.trial_ended)).toBeTruthy();
    expect(screen.getByText(billing.terms_now)).toBeTruthy();
    expect(screen.queryByText(billing.your_plan)).toBeNull();
  });

  it("loads the receipts on the tab's first open only", async () => {
    respond = (c) => {
      if (c.path === "/billing/status")
        return json({ isPaying: false, configured: true });
      if (c.path === "/billing/invoices")
        return json({
          invoices: [
            {
              id: "in_1",
              number: "A-1",
              created: "2026-03-01T10:00:00Z",
              amountPaid: 1495,
              currency: "sek",
              status: "paid",
              description: null,
              pdfUrl: "https://stripe.example/in_1.pdf",
              hostedUrl: null,
            },
          ],
        });
      return undefined;
    };
    await renderAt(() => <BillingSettingsContent />);
    const receiptsTab = await screen.findByRole("tab", {
      name: billing.tab_receipts,
    });
    expect(calls.some((c) => c.path === "/billing/invoices")).toBe(false);
    await act(async () => {
      fireEvent.click(receiptsTab);
    });
    expect(await screen.findByText("A-1")).toBeTruthy();
    expect(screen.getByText(billing.receipt_status_paid)).toBeTruthy();
    expect(screen.getByRole("link", { name: /2026-03-01/ })).toBeTruthy();
    await act(async () => {
      fireEvent.click(screen.getByRole("tab", { name: billing.tab_plan }));
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("tab", { name: billing.tab_receipts }));
    });
    expect(calls.filter((c) => c.path === "/billing/invoices").length).toBe(1);
  });
});

describe("MailSettingsContent", () => {
  it("toasts a completed connection, hands the panel no notice and drops ?mail= from the URL", async () => {
    await renderAt(
      () => <MailSettingsContent />,
      "/settings/mail?mail=connected",
    );
    expect(screen.getByTestId("mail-panel")).toBeTruthy();
    expect(mailNotice.value).toBeNull();
    expect(toastMock).toHaveBeenCalledWith({
      title: sv.mail.callback_connected_title,
      description: sv.mail.callback_connected_body,
    });
    expect(replaceMock).toHaveBeenCalledWith("/settings/mail");
  });

  it("hands a refused connection to the panel as its notice, without a toast", async () => {
    await renderAt(() => <MailSettingsContent />, "/settings/mail?mail=denied");
    expect(mailNotice.value).toBe("denied");
    expect(toastMock).not.toHaveBeenCalled();
    expect(replaceMock).toHaveBeenCalledWith("/settings/mail");
  });

  it("leaves the URL alone without a callback", async () => {
    await renderAt(() => <MailSettingsContent />, "/settings/mail");
    expect(mailNotice.value).toBeNull();
    expect(replaceMock).not.toHaveBeenCalled();
    expect(
      screen.getByRole("heading", { name: sv.settings_nav.mail }),
    ).toBeTruthy();
  });
});

describe("SecuritySettingsContent", () => {
  it("resets the analytics identity, then signs out", async () => {
    await renderAt(() => <SecuritySettingsContent />);
    expect(screen.getByTestId("security-settings")).toBeTruthy();
    expect(await screen.findByTestId("danger-zone")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: sv.common.logout }));
    expect(resetMock).toHaveBeenCalledTimes(1);
    expect(logoutMock).toHaveBeenCalledTimes(1);
    expect(resetMock.mock.invocationCallOrder[0]).toBeLessThan(
      logoutMock.mock.invocationCallOrder[0] as number,
    );
  });

  it("hides the account deletion on a sandbox", async () => {
    settings = { ...settings, is_sandbox: true };
    await renderAt(() => <SecuritySettingsContent />);
    expect(
      await screen.findByRole("button", { name: sv.common.logout }),
    ).toBeTruthy();
    expect(screen.queryByTestId("danger-zone")).toBeNull();
  });
});

describe("SendingSettingsContent", () => {
  afterEach(() => {
    remindersSending.on = true;
  });

  it("mounts no reminder schedule while reminder sending is off", async () => {
    remindersSending.on = false;
    await renderAt(() => <SendingSettingsContent />);
    await act(async () => {});
    expect(screen.queryByDisplayValue("10")).toBeNull();
    expect(
      screen.queryByText(sv.settings_invoice_form.send_reminders_label),
    ).toBeNull();
  });

  it("saves blank reminder days as 15, 30 and 45", async () => {
    await renderAt(() => <SendingSettingsContent />);
    const level1 = (await screen.findByDisplayValue("10")) as HTMLInputElement;
    for (const value of ["10", "20", "40"]) {
      fireEvent.change(screen.getByDisplayValue(value), {
        target: { value: "" },
      });
    }
    const form = level1.closest("form") as HTMLFormElement;
    await act(async () => {
      fireEvent.submit(form);
    });
    expect(calls.filter((c) => c.method === "PUT").map((c) => c.body)).toEqual([
      {
        reminder_days_level_1: 15,
        reminder_days_level_2: 30,
        reminder_days_level_3: 45,
      },
    ]);
  });

  it("saves the typed reminder days", async () => {
    await renderAt(() => <SendingSettingsContent />);
    const level1 = (await screen.findByDisplayValue("10")) as HTMLInputElement;
    fireEvent.change(level1, { target: { value: "7" } });
    await act(async () => {
      fireEvent.submit(level1.closest("form") as HTMLFormElement);
    });
    expect(calls.filter((c) => c.method === "PUT").map((c) => c.body)).toEqual([
      {
        reminder_days_level_1: 7,
        reminder_days_level_2: 20,
        reminder_days_level_3: 40,
      },
    ]);
  });
});

describe("Kopplingar sections", () => {
  it("renders the Peppol and WhatsApp sections with the back link to Kopplingar", async () => {
    await renderAt(() => <PeppolSettingsContent />);
    expect(
      screen.getByRole("heading", { name: sv.settings_nav.peppol }),
    ).toBeTruthy();
    expect(screen.getByTestId("peppol-receive")).toBeTruthy();
    expect(
      screen
        .getByRole("link", { name: new RegExp(sv.settings_nav.connections) })
        .getAttribute("href"),
    ).toBe("/settings/connections");
    cleanup();
    await renderAt(() => <WhatsAppSettingsContent />);
    expect(
      screen.getByRole("heading", { name: sv.settings_nav.whatsapp }),
    ).toBeTruthy();
  });
});
