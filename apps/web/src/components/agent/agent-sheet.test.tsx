// @vitest-environment jsdom
/**
 * agent.web.02: Accounted has no component tests of the docked assistant. These run the floating button, the provider
 * and the panel together against the routes they call (POST /agent/ask, GET /agent/conversations/{id}, the two
 * preference writes).
 */
import {
  act,
  cleanup,
  configure,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import type { ComponentProps, ReactElement } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const page = vi.hoisted(() => ({
  pathname: "/",
  refresh: vi.fn(),
  toast: vi.fn(),
  signOut: vi.fn(async () => {}),
}));
vi.mock("@/lib/navigation/use-search-params", () => ({
  usePathname: () => page.pathname,
}));
vi.mock("@/lib/navigation/app-router", () => ({
  useAppRouter: () => ({ refresh: page.refresh }),
}));
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast: page.toast }),
}));
vi.mock("@/components/auth/HrefLink", () => ({
  Link: ({ href, children }: ComponentProps<"a">) => (
    <a href={href}>{children}</a>
  ),
}));
vi.mock("@/providers/auth", () => ({
  useAuth: () => ({ getAccessToken: async () => undefined, logout: () => {} }),
}));
vi.mock("@/lib/auth/session-client", () => ({
  signOutAndNavigate: page.signOut,
}));

import {
  type CompanyContextValue,
  CompanyProvider,
} from "@/contexts/CompanyContext";
import {
  readAgentSheetSession,
  writeAgentSheetSession,
} from "@/lib/agent-panel/session-restore";
import sv from "@/messages/sv.json";
import type { AgentPanelState } from "@/types";
import {
  AgentSheetProvider,
  type OpenAgentSheetArgs,
  useAgentSheet,
} from "./AgentSheetProvider";
import AgentTrigger from "./AgentTrigger";

// The sheet is a lazy chunk: its first import can take longer than the default second.
configure({ asyncUtilTimeout: 5000 });

const THREAD = "11111111-2222-4333-8444-555555555555";

interface Sent {
  method: string;
  path: string;
  body: Record<string, unknown> | null;
}
let sent: Sent[] = [];
let answers: Record<string, () => Response | Promise<Response>> = {};

const sentTo = (path: string) => sent.filter((s) => s.path === path);

function Opener({ args }: { args: OpenAgentSheetArgs }) {
  const { openAgentSheet } = useAgentSheet();
  return (
    <button type="button" onClick={() => openAgentSheet(args)}>
      Öppna
    </button>
  );
}

function draw({
  company = {},
  identity = { displayName: "Anna", avatarId: null, isVerified: true },
  hidden = false,
  prefs,
  children = null,
}: {
  company?: Partial<CompanyContextValue>;
  identity?: ComponentProps<typeof AgentSheetProvider>["identity"];
  hidden?: boolean;
  prefs?: AgentPanelState;
  children?: ReactElement | null;
} = {}) {
  const tree = (isHidden: boolean) => (
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <CompanyProvider
        value={
          {
            company: { id: "company-1" },
            role: "owner",
            capabilities: ["ai"],
            assistantAvailable: true,
            ...company,
          } as CompanyContextValue
        }
      >
        <AgentSheetProvider identity={identity} initialPanelPrefs={prefs}>
          {children}
          <AgentTrigger hidden={isHidden} />
        </AgentSheetProvider>
      </CompanyProvider>
    </IntlProvider>
  );
  const view = render(tree(hidden));
  return { ...view, setHidden: (h: boolean) => view.rerender(tree(h)) };
}

const pill = (name: string | RegExp = /^Fråga Anna/) =>
  screen.queryByRole("button", { name });
const panel = () => screen.findByRole("dialog");
const press = (name: string) =>
  fireEvent.click(screen.getByRole("button", { name }));

async function openFromPill() {
  fireEvent.click(pill() as HTMLElement);
  return panel();
}

async function ask(question: string) {
  const box = screen.getByPlaceholderText("Skriv din fråga…");
  fireEvent.change(box, { target: { value: question } });
  fireEvent.keyDown(box, { key: "Enter" });
  await waitFor(() => expect(screen.queryByText("Tänker")).toBeNull());
}

const conversation = (
  messages: unknown[],
  over: Record<string, unknown> = {},
) =>
  Response.json({
    data: {
      conversation: {
        id: THREAD,
        intent_id: "general.help",
        context_ref: "invoice:5f3a",
        title: "Frågan om hyran",
        ...over,
      },
      messages,
    },
  });

beforeEach(() => {
  sent = [];
  answers = {
    "/agent/ask": () =>
      Response.json({
        data: { answer: "Hyran.", model: "m", conversation_id: THREAD },
      }),
  };
  page.pathname = "/";
  vi.clearAllMocks();
  window.sessionStorage.clear();
  window.innerWidth = 1600;
  window.innerHeight = 900;
  vi.stubGlobal("matchMedia", (query: string) => ({
    matches: query === "(min-width: 768px)",
    addEventListener: () => {},
    removeEventListener: () => {},
  }));
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      const path = new URL(request.url).pathname;
      const text = await request.text();
      sent.push({
        method: request.method,
        path,
        body: text ? JSON.parse(text) : null,
      });
      return (await answers[path]?.()) ?? Response.json({ data: [] });
    }),
  );
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("the floating button", () => {
  it("names the assistant and what the page is about", () => {
    page.pathname = "/invoices/new";
    draw();
    expect(pill("Fråga Anna om denna faktura")).not.toBeNull();
  });

  it.each<[string, Parameters<typeof draw>[0] & { path?: string }]>([
    ["on the chat pages", { path: "/chat/abc" }],
    ["on the verifikation editor", { path: "/bookkeeping/abc" }],
    ["when the person hid it", { hidden: true }],
    [
      "for a company that never built an assistant",
      { identity: { displayName: null, avatarId: null, isVerified: false } },
    ],
    // Fortknox: no upgrade pill (RULINGS 17).
    ["without the ai capability", { company: { capabilities: [] } }],
  ])("is not drawn %s", (_when, { path = "/", ...props }) => {
    page.pathname = path;
    draw(props);
    expect(pill(/./)).toBeNull();
  });

  it.each(["/bookkeeping", "/bookkeeping/new", "/bookkeeping/year-end"])(
    "is drawn on %s, which is not the editor",
    (path) => {
      page.pathname = path;
      draw();
      expect(pill()).not.toBeNull();
    },
  );

  it("opens the single-call console where the tool loop cannot run", async () => {
    page.pathname = "/invoices/new";
    draw({ company: { assistantAvailable: false } });
    await openFromPill();
    expect(screen.getByText("Fråga om det du ser")).toBeTruthy();
    expect(sentTo("/agent/invoke")).toEqual([]);
  });

  it("its X stores the choice, hides it at once, and the toast takes it back", async () => {
    const { setHidden } = draw();
    await act(async () => press("Dölj knappen"));
    expect(sent).toEqual([
      {
        method: "PATCH",
        path: "/user/preferences",
        body: { hide_assistant_fab: true },
      },
    ]);
    expect(pill()).toBeNull();
    expect(page.refresh).toHaveBeenCalledOnce();
    const toast = page.toast.mock.calls[0][0];
    expect(toast.title).toBe("Assistentknappen är dold");

    await act(async () => toast.action.props.onClick());
    expect(sent[1].body).toEqual({ hide_assistant_fab: false });
    expect(pill()).not.toBeNull();
    // The settings switch hides it later: the undo does not hold against that.
    setHidden(true);
    expect(pill()).toBeNull();
  });

  it("comes back with the reason when the choice was refused", async () => {
    answers["/user/preferences"] = () => new Response("", { status: 500 });
    draw();
    await act(async () => press("Dölj knappen"));
    expect(pill()).not.toBeNull();
    expect(page.toast.mock.calls[0][0].variant).toBe("destructive");
    expect(page.refresh).not.toHaveBeenCalled();
  });
});

describe("the panel", () => {
  it("asks about the page and remembers the thread for a reload", async () => {
    page.pathname = "/reports";
    draw();
    await openFromPill();
    expect(pill()).toBeNull();
    expect(readAgentSheetSession()).toBeNull();
    await ask("Vad kostade mest?");

    expect(sentTo("/agent/ask")[0].body).toEqual({
      question: "Vad kostade mest?",
      persist: true,
      conversation_id: null,
      route: "/reports",
      locale: "sv",
    });
    expect(screen.getByText("Hyran.")).toBeTruthy();
    expect(readAgentSheetSession()).toEqual({
      conversationId: THREAD,
      intentId: "general.help",
      contextRef: null,
      collapsed: false,
    });

    await ask("Och sedan?");
    expect(sentTo("/agent/ask")[1].body?.conversation_id).toBe(THREAD);
  });

  it("keeps the conversation when it is minimized, and the button brings it back", async () => {
    draw();
    const sheet = await openFromPill();
    await ask("Vad kostade mest?");
    press("Minimera");
    expect(sheet.classList.contains("hidden")).toBe(true);
    expect(readAgentSheetSession()?.collapsed).toBe(true);
    // A minimized session has no X, and its handle shows on the editor too.
    expect(screen.queryByRole("button", { name: "Dölj knappen" })).toBeNull();

    fireEvent.click(pill("Fortsätt med Anna") as HTMLElement);
    expect(screen.getByText("Hyran.")).toBeTruthy();
    expect(sheet.classList.contains("hidden")).toBe(false);
  });

  it("Stäng ends the session, for a reload too", async () => {
    draw();
    await openFromPill();
    await ask("Vad kostade mest?");
    press("Stäng");
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(readAgentSheetSession()).toBeNull();
    expect(pill()).not.toBeNull();
  });

  it("Rensa starts a new thread on the same subject", async () => {
    draw();
    await openFromPill();
    expect(screen.queryByText("Rensa")).toBeNull();
    await ask("Vad kostade mest?");
    await waitFor(() => expect(readAgentSheetSession()).not.toBeNull());
    press("Rensa: börja en ny konversation");
    expect(screen.queryByText("Hyran.")).toBeNull();
    expect(readAgentSheetSession()).toBeNull();
    await ask("En ny fråga");
    expect(sentTo("/agent/ask")[1].body?.conversation_id).toBeNull();
  });

  it("another selection on the same subject is another session", async () => {
    const bulk = (ids: string[]): OpenAgentSheetArgs => ({
      intentId: "general.help",
      contextRef: "inbox:bulk",
      intentArgs: { ids },
    });
    const view = draw({ children: <Opener args={bulk(["a", "b"])} /> });
    press("Öppna");
    await panel();
    await ask("Vad kostade mest?");
    press("Öppna");
    expect(screen.getByText("Hyran.")).toBeTruthy();
    view.unmount();

    window.sessionStorage.clear();
    function Two() {
      return (
        <>
          <Opener args={bulk(["a", "b"])} />
          <Opener args={bulk(["c", "d"])} />
        </>
      );
    }
    draw({ children: <Two /> });
    const [first, second] = screen.getAllByText("Öppna");
    fireEvent.click(first);
    await panel();
    await ask("Vad kostade mest?");
    fireEvent.click(second);
    expect(screen.queryByText("Hyran.")).toBeNull();
  });

  it("Esc closes it from inside, and leaves it alone from outside", async () => {
    draw({ children: <input aria-label="Sidans fält" /> });
    await openFromPill();
    screen.getByLabelText("Sidans fält").focus();
    fireEvent.keyDown(document.activeElement as Element, { key: "Escape" });
    expect(screen.queryByRole("dialog")).not.toBeNull();

    press("Tidigare konversationer");
    screen.getByRole("button", { name: "Tillbaka" }).focus();
    fireEvent.keyDown(document.activeElement as Element, { key: "Escape" });
    expect(screen.queryByText("Konversationer")).toBeNull();
    expect(screen.queryByRole("dialog")).not.toBeNull();

    screen.getByPlaceholderText("Skriv din fråga…").focus();
    fireEvent.keyDown(document.activeElement as Element, { key: "Escape" });
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("shows the sandbox what the assistant does instead of a chat", async () => {
    draw({ company: { isSandbox: true } });
    await openFromPill();
    expect(screen.getByText("Förhandsvisning i sandlådan")).toBeTruthy();
    expect(screen.queryByPlaceholderText("Skriv din fråga…")).toBeNull();
    expect(screen.queryByLabelText("Tidigare konversationer")).toBeNull();
    press("Skapa konto för att använda Anna");
    expect(page.signOut).toHaveBeenCalledWith(
      expect.any(Function),
      expect.any(Function),
      "/register",
    );
  });
});

describe("a thread brought back", () => {
  const stored = {
    conversationId: THREAD,
    intentId: "general.help",
    contextRef: null,
    collapsed: false,
  };
  const messages = [
    { role: "user", content: "hur gick juli?" },
    { role: "assistant", content: "Juli gick bra." },
  ];

  it("reopens after a reload with its own title and subject", async () => {
    writeAgentSheetSession(stored);
    answers[`/agent/conversations/${THREAD}`] = () => conversation(messages);
    draw();
    expect(await screen.findByText("Juli gick bra.")).toBeTruthy();
    expect(screen.getByText("Frågan om hyran")).toBeTruthy();
    const chip = screen.getByRole("link", { name: "Faktura" });
    expect(chip.getAttribute("href")).toBe("/invoices/5f3a");
    // It goes on in the same thread, in the single-call console.
    await ask("Och sedan?");
    expect(sentTo("/agent/ask")[0].body?.conversation_id).toBe(THREAD);
    expect(sentTo("/agent/invoke")).toEqual([]);
  });

  it("stays minimized when it was", async () => {
    writeAgentSheetSession({ ...stored, collapsed: true });
    answers[`/agent/conversations/${THREAD}`] = () => conversation(messages);
    draw();
    expect(await screen.findByText("Juli gick bra.")).toBeTruthy();
    expect(pill("Fortsätt med Anna")).not.toBeNull();
  });

  it("is not reopened where the built-in chat is switched off", async () => {
    writeAgentSheetSession(stored);
    draw({ company: { assistantChatEnabled: false } });
    await act(async () => {});
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(sent).toEqual([]);
  });

  it("says when it cannot open, forgets it, and tries again", async () => {
    writeAgentSheetSession(stored);
    answers[`/agent/conversations/${THREAD}`] = () =>
      new Response("", { status: 404 });
    draw();
    expect(
      await screen.findByText("Kunde inte öppna konversationen."),
    ).toBeTruthy();
    expect(readAgentSheetSession()).toBeNull();
    answers[`/agent/conversations/${THREAD}`] = () => conversation(messages);
    press("Försök igen");
    expect(await screen.findByText("Juli gick bra.")).toBeTruthy();
  });

  it("the last one picked wins over a slower first pick", async () => {
    const row = (id: string, title: string) => ({
      id,
      title,
      intent_id: "general.help",
      context_ref: null,
      pinned: false,
      updated_at: new Date().toISOString(),
      last_message_at: new Date().toISOString(),
      created_at: new Date().toISOString(),
    });
    answers["/agent/conversations"] = () =>
      Response.json({ data: [row("slow", "Långsam"), row("fast", "Snabb")] });
    let release: (r: Response) => void = () => {};
    answers["/agent/conversations/slow"] = () =>
      new Promise<Response>((resolve) => {
        release = resolve;
      });
    answers["/agent/conversations/fast"] = () =>
      conversation([{ role: "assistant", content: "Det snabba svaret" }], {
        id: "fast",
        title: "Snabb",
      });
    draw();
    await openFromPill();
    press("Tidigare konversationer");
    fireEvent.click(await screen.findByText("Långsam"));
    press("Tidigare konversationer");
    fireEvent.click(await screen.findByText("Snabb"));
    expect(await screen.findByText("Det snabba svaret")).toBeTruthy();
    await act(async () => {
      release(conversation([{ role: "assistant", content: "För sent" }]));
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    expect(screen.queryByText("För sent")).toBeNull();
    expect(readAgentSheetSession()?.conversationId).toBe("fast");
  });
});

describe("where the panel sits", () => {
  const dock = () =>
    document.documentElement.style.getPropertyValue("--agent-dock-w");
  const sheetWidth = () =>
    document.documentElement.style.getPropertyValue("--agent-sheet-w");

  it("takes its docked width from the page, and gives it back", async () => {
    draw({ prefs: { dock_width: 500 } });
    expect(
      document.documentElement.style.getPropertyValue("--agent-panel-w"),
    ).toBe("500px");
    expect(dock()).toBe("");
    const sheet = await openFromPill();
    expect(sheet.style.maxWidth).toBe("500px");
    expect([dock(), sheetWidth()]).toEqual(["510px", "510px"]);
    press("Minimera");
    expect([dock(), sheetWidth()]).toEqual(["", ""]);
    fireEvent.click(pill("Fortsätt med Anna") as HTMLElement);
    press("Stäng");
    expect([dock(), sheetWidth()]).toEqual(["", ""]);
  });

  it("the arrow keys widen it, stored once when they rest", async () => {
    draw({ prefs: { dock_width: 500 } });
    const sheet = await openFromPill();
    const handle = screen.getByRole("separator");
    vi.useFakeTimers();
    try {
      fireEvent.keyDown(handle, { key: "ArrowLeft" });
      fireEvent.keyDown(handle, { key: "ArrowLeft" });
      expect(sheet.style.maxWidth).toBe("548px");
      expect(sentTo("/user/ui-state")).toEqual([]);
      vi.advanceTimersByTime(300);
    } finally {
      vi.useRealTimers();
    }
    await waitFor(() => expect(sentTo("/user/ui-state")).toHaveLength(1));
    expect(sentTo("/user/ui-state")[0].body).toMatchObject({
      agent_panel: { dock_width: 548 },
    });
  });

  it("dragging the edge follows one pointer and lands where it let go", async () => {
    draw({ prefs: { dock_width: 500 } });
    const sheet = await openFromPill();
    const at = (type: string, clientX: number, pointerId: number) => {
      const event = new MouseEvent(type, { clientX, bubbles: true, button: 0 });
      Object.defineProperty(event, "pointerId", { value: pointerId });
      return event;
    };
    fireEvent(screen.getByRole("separator"), at("pointerdown", 1000, 1));
    expect(document.documentElement.hasAttribute("data-agent-resizing")).toBe(
      true,
    );
    fireEvent(window, at("pointermove", 950, 1));
    fireEvent(window, at("pointermove", 700, 2));
    fireEvent(window, at("pointerup", 700, 2));
    fireEvent(window, at("pointermove", 945, 1));
    fireEvent(window, at("pointermove", 950, 1));
    expect(document.documentElement.hasAttribute("data-agent-resizing")).toBe(
      true,
    );
    expect(sheet.style.maxWidth).toBe("550px");
    expect(dock()).toBe("560px");
    fireEvent(window, at("pointerup", 950, 1));
    expect(document.documentElement.hasAttribute("data-agent-resizing")).toBe(
      false,
    );
    fireEvent(window, at("pointermove", 800, 1));
    expect(sheet.style.maxWidth).toBe("550px");
  });

  it("floats free of the page, and docks again", async () => {
    draw();
    const sheet = await openFromPill();
    press("Frigör panelen");
    expect(dock()).toBe("");
    expect(sheet.style.width).toBe("420px");
    expect(screen.queryByRole("separator")).toBeNull();
    press("Docka mot högerkanten");
    expect(dock()).toBe("490px");
  });

  it("a window saved off the screen is brought back onto it", async () => {
    draw({
      prefs: { mode: "floating", float: { x: 1580, y: 880, w: 420, h: 640 } },
    });
    const sheet = await openFromPill();
    await waitFor(() =>
      expect(Number.parseFloat(sheet.style.left) + 420).toBeLessThanOrEqual(
        1600,
      ),
    );
    expect(Number.parseFloat(sheet.style.top) + 640).toBeLessThanOrEqual(900);
  });
});

describe("the console's refusals", () => {
  it.each([
    [
      () => Response.json({ error: "x" }, { status: 503 }),
      "Assistenten är inte konfigurerad",
    ],
    [
      () => Response.json({ error: "Ogiltig fråga." }, { status: 400 }),
      "Ogiltig fråga.",
    ],
    [
      () => Response.json({ data: { answer: " ", conversation_id: THREAD } }),
      "Assistenten gav inget svar. Försök igen.",
    ],
    [
      () => Promise.reject(new TypeError("offline")),
      "Kunde inte nå assistenten. Kontrollera anslutningen och försök igen.",
    ],
  ])("says what went wrong (%#)", async (answer, line) => {
    answers["/agent/ask"] = answer;
    draw();
    await openFromPill();
    await ask("Vad kostade mest?");
    expect(await screen.findByText(line)).toBeTruthy();
  });

  it("a suggestion is sent as its full question", async () => {
    draw();
    await openFromPill();
    await act(async () =>
      press("När är min nästa skatte- eller momsdeadline?"),
    );
    expect(sentTo("/agent/ask")[0].body?.question).toBe(
      "När är min nästa skatte- eller momsdeadline, och vad behöver jag göra inför den?",
    );
  });
});
