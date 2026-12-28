// @vitest-environment jsdom
/** The shell's container and banners, the signpost, Hem's Fortsätt pane, skeletons, start card and Kvittojakten (no Accounted test renders them). */
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import type { ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ResumeItem } from "@/lib/worklist/resume";
import sv from "@/messages/sv.json";
import { ChecklistSkeleton, PanesSkeleton } from "./HemSkeletons";
import HomeDomainSignpost from "./HomeDomainSignpost";
import { KvittojaktenButton } from "./KvittojaktenButton";
import { MainContainer } from "./MainContainer";
import ResumePane from "./ResumePane";
import { SandboxBanner } from "./SandboxBanner";
import { StartCard } from "./StartCard";
import { SystemNoticeBanner } from "./SystemNoticeBanner";
import { START_CARDS } from "./startkort-assets";
import { SYSTEM_NOTICE_STORAGE_KEY } from "./system-notice";

const mocks = vi.hoisted(() => ({
  pathname: "/",
  invoicer: false,
  signOut: vi.fn(async () => undefined),
  switchCompany: vi.fn(
    async (_id: string): Promise<{ error: string } | undefined> => undefined,
  ),
  toast: vi.fn(),
  openConnector: vi.fn(),
  getAccessToken: async () => undefined,
  logout: () => {},
}));
vi.mock("@/lib/navigation/use-search-params", () => ({
  usePathname: () => mocks.pathname,
}));
vi.mock("@/lib/hooks/use-is-invoicer", () => ({
  useIsInvoicer: () => mocks.invoicer,
}));
vi.mock("@/components/import/SIEImportHoldBanner", () => ({
  SIEImportHoldBanner: ({ companyId }: { companyId: string | null }) => (
    <i data-testid="hold" data-company={companyId ?? "none"} />
  ),
}));
vi.mock("@/lib/auth/session-client", () => ({
  signOutAndNavigate: mocks.signOut,
}));
vi.mock("@/providers/auth", () => ({
  useAuth: () => ({
    getAccessToken: mocks.getAccessToken,
    logout: mocks.logout,
  }),
}));
vi.mock("@/lib/company/switch-client", () => ({
  performCompanySwitch: mocks.switchCompany,
}));
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast: mocks.toast }),
}));
vi.mock("@/lib/onboarding/ai-clients", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/onboarding/ai-clients")>()),
  openAiConnector: mocks.openConnector,
}));
vi.mock("@/components/auth/HrefLink", () => ({
  Link: ({ href, ...props }: { href: string }) => <a href={href} {...props} />,
}));

beforeEach(() => {
  mocks.pathname = "/";
  mocks.invoicer = false;
  window.localStorage.clear();
  Element.prototype.scrollTo = vi.fn() as unknown as Element["scrollTo"];
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.clearAllMocks();
});

const show = (node: ReactNode) =>
  render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      {node}
    </IntlProvider>,
  );

describe("MainContainer", () => {
  const canvas = () => screen.getByTestId("hold").parentElement as HTMLElement;
  const page = (companyId: string | null = "c1") => (
    <main id="main-content">
      <MainContainer companyId={companyId}>
        <p>Sidan</p>
      </MainContainer>
    </main>
  );

  it("pads an ordinary page and holds the assistant button's corner", () => {
    mocks.pathname = "/invoices";
    render(page());
    expect(canvas().className).toContain("px-4 pb-8 pt-4 md:px-6");
    expect(canvas().className).toContain("body:has(");
  });

  it.each(["/e/general/invoice-inbox", "/chat", "/invoices/new"])(
    "gives %s the full viewport",
    (pathname) => {
      mocks.pathname = pathname;
      render(page());
      expect(canvas().className).toBe("h-full");
    },
  );

  it("polls no SIE hold for the invoicing-only role", () => {
    const { unmount } = render(page());
    expect(screen.getByTestId("hold").dataset.company).toBe("c1");
    unmount();
    mocks.invoicer = true;
    render(page());
    expect(screen.getByTestId("hold").dataset.company).toBe("none");
  });

  it("scrolls the panel to the top on every route change", () => {
    const { rerender } = render(page());
    const scrollTo = vi.mocked(Element.prototype.scrollTo);
    scrollTo.mockClear();
    rerender(page());
    expect(scrollTo).not.toHaveBeenCalled();
    mocks.pathname = "/kpi";
    rerender(page());
    expect(scrollTo).toHaveBeenCalledWith(0, 0);
  });
});

describe("SandboxBanner", () => {
  it("signs the demo user out on the way to an account", async () => {
    show(<SandboxBanner />);
    fireEvent.click(screen.getByRole("button", { name: "Skapa konto" }));
    expect(mocks.signOut).toHaveBeenCalledWith(
      mocks.getAccessToken,
      mocks.logout,
      "/register",
    );
  });

  it("closes", () => {
    const { container } = show(<SandboxBanner />);
    expect(container.textContent).toContain("Data raderas efter 24h.");
    fireEvent.click(screen.getByRole("button", { name: "Stäng" }));
    expect(container.innerHTML).toBe("");
  });
});

describe("SystemNoticeBanner", () => {
  const NOW = Date.parse("2026-09-10T12:00:00+02:00");
  const DAY = 86_400_000;

  it("shows until its deadline, then leaves an open tab by itself", () => {
    vi.useFakeTimers({ now: NOW });
    show(<SystemNoticeBanner until={NOW + 60_000} />);
    expect(screen.getByRole("status").textContent).toContain(
      sv.system_notice.high_load,
    );
    act(() => vi.advanceTimersByTime(60_000));
    expect(screen.queryByRole("status")).toBeNull();
  });

  it("waits past setTimeout's limit for a deadline a month out", () => {
    vi.useFakeTimers({ now: NOW });
    show(<SystemNoticeBanner until={NOW + 30 * DAY} />);
    act(() => vi.advanceTimersByTime(29 * DAY));
    expect(screen.queryByRole("status")).not.toBeNull();
    act(() => vi.advanceTimersByTime(DAY));
    expect(screen.queryByRole("status")).toBeNull();
  });

  it("stays closed for the deadline it was closed at", () => {
    const until = Date.now() + DAY;
    const { unmount } = show(<SystemNoticeBanner until={until} />);
    fireEvent.click(screen.getByRole("button", { name: "Stäng" }));
    expect(screen.queryByRole("status")).toBeNull();
    expect(window.localStorage.getItem(SYSTEM_NOTICE_STORAGE_KEY)).toBe(
      String(until),
    );
    unmount();
    show(<SystemNoticeBanner until={until} />);
    expect(screen.queryByRole("status")).toBeNull();
  });
});

describe("HomeDomainSignpost", () => {
  const signpost = (
    <HomeDomainSignpost
      activeCompanyName="Acme AB"
      homedCompanies={[{ id: "c2", name: "Hemma AB" }]}
      foreignCompanies={[{ id: "c1", name: "Acme AB", domain: "byra.example" }]}
    />
  );

  it("links to the other domain and switches to a company homed here", async () => {
    show(signpost);
    expect(
      screen
        .getByRole("link", { name: "Acme AB hanteras via byra.example" })
        .getAttribute("href"),
    ).toBe("https://byra.example");
    const row = screen.getByRole("button", { name: /Hemma AB/ });
    fireEvent.click(row);
    expect(mocks.switchCompany).toHaveBeenCalledWith("c2");
    await waitFor(() => expect((row as HTMLButtonElement).disabled).toBe(true));
    expect(mocks.toast).not.toHaveBeenCalled();
  });

  it("says so when the switch fails, and offers it again", async () => {
    mocks.switchCompany.mockResolvedValueOnce({ error: "persist_failed" });
    show(signpost);
    const row = screen.getByRole("button", { name: /Hemma AB/ });
    fireEvent.click(row);
    await waitFor(() =>
      expect(mocks.toast).toHaveBeenCalledWith({
        title: "Det gick inte att byta företag",
        variant: "destructive",
      }),
    );
    expect((row as HTMLButtonElement).disabled).toBe(false);
  });
});

describe("ResumePane", () => {
  const item = (over: Partial<ResumeItem>): ResumeItem => ({
    kind: "journal_draft",
    ref: "x",
    href: "/x",
    context: null,
    updated_at: "2026-09-10T08:00:00Z",
    ...over,
  });
  const rows = () =>
    screen
      .getAllByRole("link")
      .map((link) => link.textContent?.replace(/\s/g, " "));

  it("renders nothing without work to resume", () => {
    expect(show(<ResumePane items={[]} />).container.innerHTML).toBe("");
  });

  it("names each kind of work, its context and its age", () => {
    vi.useFakeTimers({ now: Date.parse("2026-09-12T09:00:00Z") });
    show(
      <ResumePane
        items={[
          item({
            ref: "1",
            kind: "invoice_draft",
            context: "Kund AB",
            amount: 1250,
            updated_at: "2026-09-12T08:00:00Z",
          }),
          item({
            ref: "2",
            kind: "invoice_unsent",
            number: "17",
            context: "Kund AB",
            late: true,
            updated_at: "2026-09-11T08:00:00Z",
          }),
          item({ ref: "3", kind: "quote_unsent", number: "O1" }),
          item({ ref: "4", kind: "quote_to_invoice", number: "O2" }),
          item({ ref: "5", context: "Hyra", href: "/bookkeeping?draft=5" }),
        ]}
      />,
    );
    expect(rows()).toEqual([
      "Utkast: faktura till Kund AB · 1 250 kri dag",
      "Skicka faktura 17 · Kund ABFörsenadi går",
      "Skicka offert O1för 2 dagar sedan",
      "Skapa faktura från offert O2för 2 dagar sedan",
      "Slutför verifikatutkast · Hyraför 2 dagar sedan",
    ]);
    expect(screen.getAllByRole("link")[4].getAttribute("href")).toBe(
      "/bookkeeping?draft=5",
    );
  });

  it("names the salary run's next step", () => {
    vi.useFakeTimers({ now: Date.parse("2026-09-10T09:00:00Z") });
    show(
      <ResumePane
        items={(["draft", "review", "approved", "paid"] as const).map(
          (salaryStatus) =>
            item({
              ref: salaryStatus,
              kind: "salary_run",
              context: "2026-08",
              salaryStatus,
            }),
        )}
      />,
    );
    expect(rows()).toEqual([
      "Beräkna lönekörning 2026-08i dag",
      "Granska lönekörning 2026-08i dag",
      "Markera lönekörning 2026-08 utbetaldi dag",
      "Bokför lönekörning 2026-08i dag",
    ]);
  });
});

describe("HemSkeletons", () => {
  it("draws each view in its own shape", () => {
    const bars = (node: ReactNode) => {
      const { container, unmount } = render(node);
      const count = container.querySelectorAll(".skeleton-shimmer").length;
      unmount();
      return count;
    };
    expect(bars(<ChecklistSkeleton />)).toBe(7);
    expect(bars(<PanesSkeleton />)).toBe(18);
    expect(bars(<PanesSkeleton view="borja" />)).toBe(8);
    expect(bars(<PanesSkeleton view="gjort" />)).toBe(17);
  });
});

describe("StartCard", () => {
  const card = {
    card: "venice",
    title: "Titel",
    body: "Text",
    primary: { label: "Hämta", href: "/import?mode=migration" },
  } as const;

  it("draws the painting, the way in as a link and the second as a button", () => {
    const onClick = vi.fn();
    const { container } = show(
      <StartCard
        {...card}
        layout="center"
        eyebrow="Kom igång"
        secondary={{ label: "Skapa", onClick }}
      />,
    );
    const img = container.querySelector("img");
    expect(img?.getAttribute("src")).toBe("/startkort/venice.webp");
    expect(img?.getAttribute("height")).toBe("1466");
    expect(screen.getByText("Kom igång")).toBeTruthy();
    expect(
      screen.getByRole("link", { name: "Hämta" }).getAttribute("href"),
    ).toBe("/import?mode=migration");
    fireEvent.click(screen.getByRole("button", { name: "Skapa" }));
    expect(onClick).toHaveBeenCalledTimes(1);
    expect(container.querySelector(".sm\\:hidden")).toBeNull();
  });

  it("holds the ground under the text on a phone, floats the channels and closes", () => {
    const onDismiss = vi.fn();
    const { container } = show(
      <StartCard
        {...card}
        layout="side-right"
        floatIcons
        onDismiss={onDismiss}
        dismissLabel="Dölj"
      />,
    );
    expect(container.querySelector(".sm\\:hidden")).not.toBeNull();
    expect(container.querySelectorAll(".rounded-full > svg").length).toBe(5);
    fireEvent.click(screen.getByRole("button", { name: "Dölj" }));
    expect(onDismiss).toHaveBeenCalledTimes(1);
  });

  it("keeps each card's scrim in the hue of its ground", () => {
    for (const { ground, groundRgb } of Object.values(START_CARDS)) {
      const hex = groundRgb
        .split(", ")
        .map((n) => Number(n).toString(16).padStart(2, "0"))
        .join("");
      expect(`#${hex.toUpperCase()}`).toBe(ground);
    }
  });
});

describe("KvittojaktenButton", () => {
  it("renders nothing while no client is connected", () => {
    expect(show(<KvittojaktenButton clients={[]} />).container.innerHTML).toBe(
      "",
    );
  });

  it("names the two connections once, then opens the client with the prompt", () => {
    const onOpen = vi.fn();
    show(<KvittojaktenButton clients={["claude"]} onOpen={onOpen} />);
    const button = screen.getByRole("button", { name: "Kvittojakten" });
    fireEvent.click(button);
    expect(mocks.openConnector).not.toHaveBeenCalled();
    expect(screen.getByText("Fortknox är kopplat till Claude.")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Kör Kvittojakten" }));
    expect(mocks.openConnector).toHaveBeenCalledTimes(1);
    expect(
      decodeURIComponent(
        mocks.openConnector.mock.calls[0][0].replaceAll("+", " "),
      ),
    ).toContain('kind "agent:kvittojakten" och client "claude"');
    expect(onOpen).toHaveBeenCalledTimes(1);

    fireEvent.click(button);
    expect(mocks.openConnector).toHaveBeenCalledTimes(2);
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("offers the other connected clients behind the chevron", () => {
    show(
      <KvittojaktenButton
        clients={["claude", "chatgpt"]}
        preferredClient="chatgpt"
      />,
    );
    expect(
      screen.getByRole("button", { name: "Kvittojakten" }).title,
    ).toContain("ChatGPT");
    expect(
      screen.getByRole("button", { name: "Välj en annan agent" }),
    ).toBeTruthy();
  });
});
