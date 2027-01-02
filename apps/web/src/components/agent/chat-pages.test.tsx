// @vitest-environment jsdom
/**
 * agent.web.03: Accounted has no component tests of the /chat panes, the approval card or the markdown answer. These
 * run them against the routes they call, with the thread itself and the proposal's preview (their own tests) stood in.
 */
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import type { ComponentProps, ReactElement } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const page = vi.hoisted(() => ({
  pathname: "/chat",
  push: vi.fn(),
  replace: vi.fn(),
  signOut: vi.fn(async (..._args: unknown[]) => {}),
  openSheet: vi.fn(),
  chat: {} as Record<string, unknown>,
  console: {} as Record<string, unknown>,
  preview: {} as Record<string, unknown>,
}));
vi.mock("@/lib/navigation/use-search-params", () => ({
  usePathname: () => page.pathname,
}));
vi.mock("@/lib/navigation/app-router", () => ({
  useAppRouter: () => ({ push: page.push, replace: page.replace }),
}));
vi.mock("@/components/auth/HrefLink", () => ({
  Link: (props: ComponentProps<"a">) => <a {...props} data-routed />,
}));
vi.mock("@/providers/auth", () => ({
  useAuth: () => ({ getAccessToken: async () => undefined, logout: () => {} }),
}));
vi.mock("@/lib/auth/session-client", () => ({
  signOutAndNavigate: page.signOut,
}));
vi.mock("./AgentSheetProvider", () => ({
  useAgentSheet: () => ({
    identity: { displayName: "Anna", avatarId: null, isVerified: true },
    openAgentSheet: page.openSheet,
  }),
}));
vi.mock("./AgentChat", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./AgentChat")>()),
  default: (props: Record<string, unknown>) => {
    page.chat = props;
    return <div data-testid="agent-chat" />;
  },
}));
vi.mock("./AskConsole", () => ({
  default: (props: Record<string, unknown>) => {
    page.console = props;
    return <div data-testid="ask-console" />;
  },
}));
vi.mock(
  "@/components/pending-operations/OperationPreview",
  async (importOriginal) => ({
    ...(await importOriginal<
      typeof import("@/components/pending-operations/OperationPreview")
    >()),
    OperationPreview: ({ op }: { op: Record<string, unknown> }) => {
      page.preview = op;
      return <div data-testid="preview" />;
    },
  }),
);
vi.mock("@/components/pending-operations/use-account-names", () => ({
  useAccountNamesSource: () => ({}),
}));

import {
  type CompanyContextValue,
  CompanyProvider,
} from "@/contexts/CompanyContext";
import sv from "@/messages/sv.json";
import ApprovalCard from "./ApprovalCard";
import ChatConversationView from "./ChatConversationView";
import ChatEmptyState from "./ChatEmptyState";
import ChatNewStarter from "./ChatNewStarter";
import ChatSidebar from "./ChatSidebar";
import type { ConversationRow } from "./conversation-display";
import MarkdownMessage from "./MarkdownMessage";

interface Sent {
  method: string;
  path: string;
  body: Record<string, unknown> | null;
}
let sent: Sent[] = [];
let answers: Record<string, (() => Response)[]> = {};

function draw(
  element: ReactElement,
  company: Partial<CompanyContextValue> = {},
) {
  return render(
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
        {element}
      </CompanyProvider>
    </IntlProvider>,
  );
}

const button = (name: string | RegExp) =>
  screen.getByRole("button", { name }) as HTMLButtonElement;
const press = (name: string | RegExp) => fireEvent.click(button(name));
const href = (name: string) =>
  screen.getByRole("link", { name }).getAttribute("href");

beforeEach(() => {
  sent = [];
  answers = {};
  page.pathname = "/chat";
  page.chat = {};
  page.console = {};
  page.preview = {};
  vi.clearAllMocks();
  localStorage.clear();
  Element.prototype.scrollIntoView = vi.fn();
  Element.prototype.hasPointerCapture = vi.fn(() => false);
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
      const answer = answers[path]?.shift();
      return answer ? answer() : Response.json({ data: {} });
    }),
  );
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("the approval card", () => {
  const COMMIT = "/pending-operations/op-1/commit";
  const REJECT = "/pending-operations/op-1/reject";
  const ACTIVATE = "/bookkeeping/accounts/activate";
  const card = (
    props: Partial<ComponentProps<typeof ApprovalCard>> = {},
    company: Partial<CompanyContextValue> = {},
  ) =>
    draw(
      <ApprovalCard
        operationId="op-1"
        riskLevel="low"
        message="Operation staged for review"
        {...props}
      />,
      company,
    );

  async function pickCategory(name: string) {
    press("Avslå");
    fireEvent.keyDown(screen.getByRole("combobox"), { key: "ArrowDown" });
    fireEvent.click(await screen.findByRole("option", { name }));
  }

  it("names the proposal, its risk and the period", () => {
    card({
      operationNumber: 2357,
      riskLevel: "medium",
      periodStatus: { status: "locked", lock_date: "2026-06-30" },
    });
    expect(screen.getByText("Förslag 2357 · risk medel")).toBeTruthy();
    expect(screen.getByText(/Period låst/).textContent).toContain("2026-06-30");
    expect(screen.queryByTestId("preview")).toBeNull();
  });

  it("draws the preview by the stored type, else by the tool's name without its prefix", () => {
    const view = card({
      preview: { amount: 1 },
      toolName: "gnubok_create_invoice",
      params: { document_id: "d1" },
    });
    expect(page.preview).toEqual({
      operation_type: "create_invoice",
      preview_data: { amount: 1 },
      params: { document_id: "d1" },
    });
    view.unmount();
    card({
      preview: {},
      toolName: "gnubok_create_invoice",
      operationType: "attach_document",
    });
    expect(page.preview.operation_type).toBe("attach_document");
  });

  it("a high risk is approved only after the word itself", async () => {
    card({ riskLevel: "high" });
    expect(button("Godkänn").disabled).toBe(true);
    const box = screen.getByLabelText("Bekräfta med ordet godkänn");
    fireEvent.change(box, { target: { value: "ja" } });
    expect(button("Godkänn").disabled).toBe(true);
    fireEvent.change(box, { target: { value: " Godkänn " } });
    press("Godkänn");
    await screen.findByText("Godkänt");
    expect(sent).toEqual([{ method: "POST", path: COMMIT, body: null }]);
  });

  it.each([
    [
      { journal_entry_id: "j1", invoice_id: "i1" },
      "Öppna verifikation",
      "/bookkeeping/j1",
    ],
    [{ invoice_id: "i1" }, "Öppna faktura", "/invoices/i1"],
    [
      { supplier_invoice_id: "s1" },
      "Öppna leverantörsfaktura",
      "/supplier-invoices/s1",
    ],
    [{ customer_id: "c1" }, "Öppna kund", "/customers/c1"],
    [
      { booked_count: 1, booked: [{ journal_entry_id: "j9" }] },
      "Öppna verifikation",
      "/bookkeeping/j9",
    ],
    [
      { booked_count: 3, skipped_count: 2 },
      "Öppna bokföringen",
      "/bookkeeping",
    ],
  ])("leads to what was made: %o", async (data, label, target) => {
    answers[COMMIT] = [() => Response.json({ data })];
    card();
    press("Godkänn");
    await screen.findByText("Godkänt");
    expect(href(label)).toBe(target);
  });

  it("counts what a bulk approval booked and skipped", async () => {
    answers[COMMIT] = [
      () => Response.json({ data: { booked_count: 3, skipped_count: 2 } }),
    ];
    card();
    press("Godkänn");
    expect(
      await screen.findByText("3 underlag bokförda · 2 överhoppade"),
    ).toBeTruthy();
  });

  it("activates the missing accounts and approves again", async () => {
    answers[COMMIT] = [
      () =>
        Response.json(
          {
            error: {
              code: "ACCOUNTS_NOT_IN_CHART",
              message: "Konton saknas",
              account_numbers: ["6110", "6540"],
            },
          },
          { status: 400 },
        ),
    ];
    card();
    press("Godkänn");
    expect(await screen.findByText("6110, 6540")).toBeTruthy();
    press("Aktivera och godkänn");
    await screen.findByText("Godkänt");
    expect(sent.map((s) => s.path)).toEqual([COMMIT, ACTIVATE, COMMIT]);
    expect(sent[1].body).toEqual({ account_numbers: ["6110", "6540"] });
  });

  it("shows the server's own reason when the approval was refused", async () => {
    answers[COMMIT] = [
      () =>
        Response.json(
          { error: { code: "SOMETHING_ELSE", message: "Perioden är låst." } },
          { status: 409 },
        ),
    ];
    card();
    press("Godkänn");
    expect(await screen.findByText("Perioden är låst.")).toBeTruthy();
    expect(screen.queryByText("Godkänt")).toBeNull();
  });

  it("a rejection says what was wrong, and asks for another proposal", async () => {
    const onRequestCorrection = vi.fn();
    card({ onRequestCorrection });
    press("Avslå");
    expect(button("Avvisa").disabled).toBe(true);
    press("Avbryt");
    await pickCategory("Fel belopp");
    fireEvent.change(screen.getByLabelText("Notering"), {
      target: { value: " ska vara 400 " },
    });
    press("Avvisa");
    await screen.findByText(/Avslaget/);
    expect(sent).toEqual([
      {
        method: "POST",
        path: REJECT,
        body: {
          rejection_category: "wrong_amount",
          rejection_reason: "ska vara 400",
        },
      },
    ]);
    expect(onRequestCorrection).toHaveBeenCalledExactlyOnceWith(
      "Jag avvisade förslaget. Det som var fel: Fel belopp, ska vara 400. Föreslå en korrigerad bokning.",
    );
  });

  it("asks for no new proposal, and sells nothing, where AI is switched off", async () => {
    const onRequestCorrection = vi.fn();
    card({ onRequestCorrection }, { capabilities: [] });
    await pickCategory("Dubblett");
    expect(screen.getByText("Din anledning sparas på förslaget.")).toBeTruthy();
    expect(screen.queryByText("Uppgradera")).toBeNull();
    press("Avvisa");
    await screen.findByText(/Avslaget/);
    expect(sent[0].body).toEqual({ rejection_category: "duplicate" });
    expect(onRequestCorrection).not.toHaveBeenCalled();
  });

  it("is locked for a read-only member", () => {
    card({}, { role: "viewer" });
    expect(button("Godkänn").disabled).toBe(true);
    expect(button("Avslå").disabled).toBe(true);
    expect(button("Godkänn").title).toBe(sv.common.viewer_disabled_tooltip);
  });
});

describe("the start of a conversation", () => {
  it("opens the console ready to type in, and takes its first answer to the thread's address once", () => {
    draw(<ChatEmptyState />);
    expect(screen.getByTestId("ask-console")).toBeTruthy();
    expect(page.console).toMatchObject({
      autoFocusComposer: true,
      initialConversationId: null,
    });
    act(() => {
      (page.console.onConversationCreated as (id: string) => void)("t1");
    });
    act(() => {
      (page.console.onConversationCreated as (id: string) => void)("t2");
    });
    expect(page.replace).toHaveBeenCalledExactlyOnceWith("/chat/t1");
  });

  it("runs another intent in the tool loop, and waits for its first turn", () => {
    draw(<ChatNewStarter intentId="vat.review" seedUserMessage="Juli?" />);
    expect(page.chat).toMatchObject({
      intentId: "vat.review",
      seedUserMessage: "Juli?",
      initialMessages: [],
    });
    expect(page.chat.onConversationIdChange).toBeUndefined();
    act(() => {
      (page.chat.onFirstTurnComplete as (id: string) => void)("t1");
    });
    expect(page.replace).toHaveBeenCalledExactlyOnceWith("/chat/t1");
  });

  it("the sandbox leads to an account", () => {
    draw(<ChatEmptyState />, { isSandbox: true });
    expect(screen.getByText("Avstängd i sandlådan")).toBeTruthy();
    press("Skapa konto för att använda Anna");
    expect(page.signOut.mock.calls[0][2]).toBe("/register");
  });

  it("where AI is switched off it leads to the switch, not to a price", () => {
    draw(<ChatEmptyState />, { capabilities: [] });
    expect(screen.queryByTestId("ask-console")).toBeNull();
    expect(screen.getByText("Avstängd för företaget")).toBeTruthy();
    expect(href("Öppna Datadelning och AI")).toBe("/settings/data-sharing");
  });
});

describe("an opened conversation", () => {
  const MESSAGES = [
    { role: "user", content: "Hur gick juli?" },
    { role: "assistant", content: "  " },
    { role: "assistant", content: "Bra." },
  ];

  it("general help goes on in the console, without its empty turns", () => {
    draw(
      <ChatConversationView
        conversationId="t1"
        intentId="general.help"
        contextRef={null}
        title="Juli"
        rawMessages={MESSAGES}
      />,
    );
    expect(screen.getByRole("heading").textContent).toBe("Juli");
    expect(href("Tillbaka till konversationer")).toBe("/chat");
    expect(page.console).toMatchObject({
      initialConversationId: "t1",
      initialMessages: [
        { role: "user", text: "Hur gick juli?" },
        { role: "assistant", text: "Bra." },
      ],
    });
  });

  it("another intent keeps its unanswered proposals", () => {
    draw(
      <ChatConversationView
        conversationId="t1"
        intentId="vat.review"
        contextRef="report:vat:2026-07"
        title="Moms"
        rawMessages={MESSAGES}
        stagedOperations={[
          {
            id: "op-1",
            operation_type: "create_voucher",
            title: "Bok",
            preview_data: {},
            params: {},
            risk_level: "low",
          } as never,
        ]}
      />,
    );
    expect(page.chat).toMatchObject({
      initialConversationId: "t1",
      contextRef: "report:vat:2026-07",
    });
    expect(JSON.stringify(page.chat.initialMessages)).toContain("op-1");
  });

  it("the sandbox shows what the assistant does", () => {
    draw(
      <ChatConversationView
        conversationId="t1"
        intentId="general.help"
        contextRef={null}
        title="Juli"
        rawMessages={[]}
      />,
      { isSandbox: true },
    );
    expect(screen.getByText("Förhandsvisning i sandlådan")).toBeTruthy();
    expect(screen.queryByTestId("ask-console")).toBeNull();
  });
});

describe("the conversation list", () => {
  const NOW = Date.now();
  const row = (id: string, title: string | null, over = {}) =>
    ({
      id,
      intent_id: "general.help",
      context_ref: null,
      title,
      pinned: false,
      created_at: new Date(NOW).toISOString(),
      last_message_at: new Date(NOW).toISOString(),
      last_message_preview: `Om ${title}`,
      ...over,
    }) as ConversationRow;
  const list = (rows = [row("t1", "Juli"), row("t2", "Augusti")]) =>
    draw(<ChatSidebar initialConversations={rows} renderedAt={NOW} />);

  it("starts as a rail, and remembers that it was opened", async () => {
    const view = list();
    press("Visa konversationer");
    expect(localStorage.getItem("Accounted:chat-sidebar-collapsed")).toBe(
      "false",
    );
    expect(
      screen.queryByRole("button", { name: "Visa konversationer" }),
    ).toBeNull();
    view.unmount();
    list();
    await waitFor(() =>
      expect(
        screen.queryByRole("button", { name: "Visa konversationer" }),
      ).toBeNull(),
    );
    press("Dölj konversationer");
    expect(localStorage.getItem("Accounted:chat-sidebar-collapsed")).toBe(
      "true",
    );
  });

  it("searches, and says when nothing matches", () => {
    list();
    const box = screen.getByPlaceholderText("Sök…");
    fireEvent.change(box, { target: { value: "augu" } });
    expect(screen.queryByText("Juli")).toBeNull();
    expect(screen.getByText("Augusti")).toBeTruthy();
    fireEvent.change(box, { target: { value: "zzz" } });
    expect(screen.getByText("Inga träffar.")).toBeTruthy();
    press("Rensa sökning");
    expect(screen.getByText("Juli")).toBeTruthy();
  });

  it("archiving the open conversation leaves it, another one does not", async () => {
    page.pathname = "/chat/t1";
    list();
    const archive = (i: number) =>
      fireEvent.click(
        screen.getAllByRole("button", { name: "Arkivera konversation" })[i],
      );
    archive(1);
    await waitFor(() => expect(sent).toHaveLength(1));
    await waitFor(() => expect(screen.queryByText("Augusti")).toBeNull());
    expect(sent[0].path).toBe("/agent/conversations/t2");
    expect(page.push).not.toHaveBeenCalled();
    archive(0);
    await waitFor(() => expect(page.push).toHaveBeenCalledWith("/chat"));
  });

  it("renames in place on Enter, and not on Escape", async () => {
    list([row("t1", "Juli")]);
    const edit = () => {
      press("Byt namn på konversation");
      const box = screen.getByLabelText("Nytt namn på konversationen");
      fireEvent.change(box, { target: { value: "Sommaren" } });
      return box;
    };
    fireEvent.keyDown(edit(), { key: "Escape" });
    expect(screen.getByText("Juli")).toBeTruthy();
    expect(sent).toEqual([]);
    const box = edit();
    box.focus();
    fireEvent.keyDown(box, { key: "Enter" });
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]).toMatchObject({
      method: "PATCH",
      path: "/agent/conversations/t1",
      body: { title: "Sommaren" },
    });
    expect(screen.getByText("Sommaren")).toBeTruthy();
  });

  it("a new conversation opens in the panel", () => {
    list([]);
    expect(
      screen.getByText(
        "Inga konversationer ännu. Klicka på + Ny för att börja.",
      ),
    ).toBeTruthy();
    press("+ Ny");
    expect(page.openSheet).toHaveBeenCalledWith({ intentId: "general.help" });
  });
});

describe("a markdown answer", () => {
  it("routes links into the app and opens the others beside it", () => {
    draw(
      <MarkdownMessage
        text={
          '[Fakturan](/invoices/1 "Visa") [Skatteverket](https://skatteverket.se) [Fel](//evil.example)'
        }
      />,
    );
    const inside = screen.getByRole("link", { name: "Fakturan" });
    expect(inside.hasAttribute("data-routed")).toBe(true);
    expect(inside.getAttribute("title")).toBe("Visa");
    for (const name of ["Skatteverket", "Fel"]) {
      const outside = screen.getByRole("link", { name });
      expect(outside.hasAttribute("data-routed")).toBe(false);
      expect(outside.getAttribute("target")).toBe("_blank");
      expect(outside.getAttribute("rel")).toBe("noopener noreferrer");
    }
  });

  it("draws a table in its own scroller", () => {
    draw(<MarkdownMessage text={"| Konto |\n| --- |\n| 1930 |"} />);
    expect(screen.getByRole("table").parentElement?.className).toBe(
      "overflow-x-auto",
    );
  });
});
