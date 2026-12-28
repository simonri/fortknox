// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  type CompanyContextValue,
  CompanyProvider,
} from "@/contexts/CompanyContext";
import sv from "@/messages/sv.json";
import CompanySwitcher from "./CompanySwitcher";

const mocks = vi.hoisted(() => ({
  performCompanySwitch: vi.fn(),
  toast: vi.fn(),
}));
vi.mock("@/lib/company/switch-client", () => ({
  performCompanySwitch: mocks.performCompanySwitch,
}));
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast: mocks.toast }),
}));
vi.mock("@/components/auth/HrefLink", () => ({
  Link: ({ href, children }: { href: string; children: ReactNode }) => (
    <a href={href}>{children}</a>
  ),
}));

const row = (id: string, name: string, role = "owner", createdAt?: string) => ({
  company: { id, name, created_at: createdAt },
  role,
});

function show(
  over: Partial<CompanyContextValue> = {},
  props: Parameters<typeof CompanySwitcher>[0] = {},
) {
  const companies = over.companies ?? [
    row("a", "Alfa AB"),
    row("b", "Beta AB", "admin"),
  ];
  const value: CompanyContextValue = {
    company: companies[0]?.company ?? null,
    role: "owner",
    isTeamMember: false,
    team: null,
    isSandbox: false,
    capabilities: [],
    assistantAvailable: true,
    trialEndsAt: null,
    entitlementState: "paid",
    trialExpiredAt: null,
    ...over,
    companies,
  };
  return render(
    <IntlProvider locale="sv" messages={sv}>
      <CompanyProvider value={value}>
        <CompanySwitcher {...props} />
      </CompanyProvider>
    </IntlProvider>,
  );
}

const open = () =>
  fireEvent.click(document.querySelector("[aria-haspopup=listbox]") as Element);
const names = () =>
  screen.getAllByRole("option").map((option) => option.textContent);

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("CompanySwitcher", () => {
  it("lists the companies with the role of a non-owner, and switches to the one pressed", async () => {
    mocks.performCompanySwitch.mockResolvedValue(undefined);
    show();
    open();
    expect(names()).toEqual(["Alfa AB", "Beta ABAdmin"]);
    fireEvent.click(screen.getAllByRole("option")[1]);
    expect(mocks.performCompanySwitch).toHaveBeenCalledWith("b");
  });

  it("closes without a switch when the active company is pressed", () => {
    show();
    open();
    fireEvent.click(screen.getAllByRole("option")[0]);
    expect(mocks.performCompanySwitch).not.toHaveBeenCalled();
    expect(screen.queryAllByRole("option")).toEqual([]);
  });

  it.each([
    ["not_member", sv.company_switcher.error_no_access],
    ["company_locked", sv.company_switcher.error_locked],
    ["persist_failed", sv.company_switcher.error_switch_failed],
  ])("a refused switch (%s) says why", async (error, title) => {
    mocks.performCompanySwitch.mockResolvedValue({ error });
    show();
    open();
    fireEvent.click(screen.getAllByRole("option")[1]);
    await vi.waitFor(() =>
      expect(mocks.toast).toHaveBeenCalledWith({
        title,
        variant: "destructive",
      }),
    );
  });

  it("carries a search field from the sixth company, and Enter takes the only hit", () => {
    mocks.performCompanySwitch.mockResolvedValue(undefined);
    const five = ["Alfa", "Beta", "Gamma", "Delta", "Epsilon"].map((n) =>
      row(n, n),
    );
    show({ companies: five });
    open();
    expect(screen.queryByRole("textbox")).toBeNull();
    cleanup();

    show({ companies: [...five, row("Zeta", "Zeta")] });
    open();
    const search = screen.getByRole("textbox");
    fireEvent.change(search, { target: { value: "ta" } });
    expect(names()).toEqual(["Beta", "Delta", "Zeta"]);
    fireEvent.keyDown(search, { key: "Enter" });
    expect(mocks.performCompanySwitch).not.toHaveBeenCalled();
    fireEvent.change(search, { target: { value: " zeta " } });
    fireEvent.keyDown(search, { key: "Enter" });
    expect(mocks.performCompanySwitch).toHaveBeenCalledWith("Zeta");
    fireEvent.change(search, { target: { value: "saknas" } });
    expect(screen.getByText(sv.company_switcher.no_results)).toBeTruthy();
  });

  it("shows a locked company without letting it be entered", () => {
    show({ lockedCompanyIds: ["b"] });
    open();
    expect(names()).toEqual(["Alfa AB"]);
    expect(screen.getByText("Beta AB")).toBeTruthy();
    expect(screen.getByText(sv.company_switcher.locked_note)).toBeTruthy();
  });

  it("two companies of one name say when each was created", () => {
    show({
      companies: [
        row("a", "Alfa AB", "owner", "2025-01-02T10:00:00Z"),
        row("b", "Alfa AB", "owner", "2026-03-04T10:00:00Z"),
      ],
    });
    open();
    expect(names()[0]).toContain("2025");
    expect(names()[1]).toContain("2026");
  });

  it("without a company it is the door to add one, and nothing in the sandbox", () => {
    show({ companies: [], addCompanyHref: "/onboarding" });
    expect(screen.getByRole("link").getAttribute("href")).toBe("/onboarding");
    cleanup();
    const { container } = show({ companies: [], isSandbox: true });
    expect(container.innerHTML).toBe("");
  });

  it("the row variant shows the initials tile, the name and what trails it", () => {
    show({}, { variant: "row", trailing: <span>2026</span> });
    expect(screen.getByText("AA")).toBeTruthy();
    expect(screen.getByText("2026")).toBeTruthy();
    open();
    expect(names()).toHaveLength(2);
  });

  it("signposts the companies managed on another domain", () => {
    show({
      foreignCompanies: [{ id: "f", name: "Fjärran AB", domain: "byra.se" }],
    });
    open();
    expect(screen.getByText("Fjärran AB")).toBeTruthy();
    expect(screen.getByText(/byra\.se/)).toBeTruthy();
    expect(names()).toHaveLength(2);
  });
});
