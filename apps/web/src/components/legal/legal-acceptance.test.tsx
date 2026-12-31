// @vitest-environment jsdom
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import type { ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { currentAcceptanceVersions } from "@/lib/legal/acceptance";
import sv from "@/messages/sv.json";
import {
  LegalAcceptanceDialog,
  type LegalAcceptanceDialogProps,
} from "./LegalAcceptanceDialog";
import { LegalAcceptanceGate } from "./LegalAcceptanceGate";

/** workspace.web.02: Accounted does not test the prompt; its route is services/api's test_legal_accept_route.py. */
const mocks = vi.hoisted(() => ({
  apiFetch: vi.fn(),
  refresh: vi.fn(),
  toast: vi.fn(),
}));
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch: mocks.apiFetch }));
vi.mock("@/lib/navigation/app-router", () => ({
  useAppRouter: () => ({ refresh: mocks.refresh }),
}));
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast: mocks.toast }),
}));
vi.mock("@/components/auth/HrefLink", () => ({
  Link: ({ children, ...props }: { children?: ReactNode; href: string }) => (
    <a {...props}>{children}</a>
  ),
}));

const words = sv.legal_acceptance;
const COMPANY = { id: "c1", name: "Bolaget AB" };

function show(node: ReactNode) {
  return render(
    <IntlProvider locale="sv" messages={sv}>
      {node}
    </IntlProvider>,
  );
}
const prompt = (props: Partial<LegalAcceptanceDialogProps> = {}) =>
  show(
    <LegalAcceptanceDialog
      documents={currentAcceptanceVersions()}
      initialAnalytics={null}
      company={COMPANY}
      canDecideForCompany
      {...props}
    />,
  );
const press = (name: string) =>
  fireEvent.click(screen.getByRole("button", { name }));
const sent = () => JSON.parse(mocks.apiFetch.mock.calls[0][1].body);

beforeEach(() => {
  mocks.apiFetch.mockImplementation(async () => new Response("{}"));
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("LegalAcceptanceDialog", () => {
  it("asks for the current terms and DPA, and links the policy beside them", () => {
    prompt();
    expect(
      screen
        .getAllByRole("link")
        .map((link) => [link.textContent, link.getAttribute("href")]),
    ).toEqual([
      [words.doc_terms, "/terms"],
      [words.doc_dpa, "/dpa"],
      [words.doc_privacy, "/privacy"],
      [words.export_link, "/import#full-archive"],
    ]);
  });

  it("starts with both choices off and sends them as set", async () => {
    prompt();
    const [analytics, contribution] = screen.getAllByRole("switch");
    expect(analytics.getAttribute("aria-checked")).toBe("false");
    expect(contribution.getAttribute("aria-checked")).toBe("false");
    fireEvent.click(contribution);
    press(words.accept_documents);
    await waitFor(() => expect(mocks.refresh).toHaveBeenCalledTimes(1));
    expect(mocks.apiFetch.mock.calls[0][0]).toBe("/legal/accept");
    expect(sent()).toEqual({
      documents: [
        { key: "terms", version: "2026-11-04" },
        { key: "dpa", version: "2026-10-21" },
      ],
      method: "accept_documents",
      analytics_consent: false,
      company_id: "c1",
      content_contribution: true,
    });
  });

  it("Godkänn allt switches every choice on", async () => {
    prompt();
    press(words.accept_all);
    await waitFor(() => expect(mocks.refresh).toHaveBeenCalled());
    expect(sent()).toMatchObject({
      method: "accept_all",
      analytics_consent: true,
      content_contribution: true,
    });
  });

  it("asks only an owner or admin about the company, and keeps an earlier yes to analytics", async () => {
    prompt({ canDecideForCompany: false, initialAnalytics: true });
    expect(screen.getAllByRole("switch")).toHaveLength(1);
    press(words.accept_documents);
    await waitFor(() => expect(mocks.refresh).toHaveBeenCalled());
    expect(sent()).toMatchObject({ analytics_consent: true, company_id: "c1" });
    expect(sent()).not.toHaveProperty("content_contribution");
  });

  it("names no company where none is open", async () => {
    prompt({ company: null });
    expect(screen.queryByRole("link", { name: words.export_link })).toBeNull();
    press(words.accept_all);
    await waitFor(() => expect(mocks.refresh).toHaveBeenCalled());
    expect(sent()).not.toHaveProperty("company_id");
    expect(sent()).not.toHaveProperty("content_contribution");
  });

  it("reads the new documents when they changed meanwhile, and says when saving failed", async () => {
    mocks.apiFetch.mockResolvedValueOnce(new Response("{}", { status: 409 }));
    prompt();
    press(words.accept_documents);
    await waitFor(() => expect(mocks.refresh).toHaveBeenCalledTimes(1));
    expect(mocks.toast).toHaveBeenCalledWith({ title: words.stale });

    mocks.apiFetch.mockResolvedValueOnce(new Response("{}", { status: 500 }));
    press(words.accept_documents);
    await waitFor(() =>
      expect(mocks.toast).toHaveBeenLastCalledWith(
        expect.objectContaining({
          title: words.failed,
          variant: "destructive",
        }),
      ),
    );
    expect(mocks.refresh).toHaveBeenCalledTimes(1);
  });
});

describe("LegalAcceptanceGate", () => {
  it("puts no prompt in front of the app while the prompt is switched off", () => {
    const view = show(
      // biome-ignore lint/a11y/useValidAriaRole: the company role LegalAcceptanceGate takes, not an ARIA role.
      <LegalAcceptanceGate
        state={{ pending: ["terms", "dpa"], analyticsConsent: null }}
        pathname="/"
        company={COMPANY}
        role="owner"
      />,
    );
    expect(view.container.textContent).toBe("");
    expect(screen.queryByRole("dialog")).toBeNull();
  });
});
