// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { isNotFound } from "@tanstack/react-router";
import { cleanup, render, waitFor } from "@testing-library/react";
import { Component, type ComponentType, type ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { DashboardContext } from "@/lib/dashboard/context";
import sv from "@/messages/sv.json";

/**
 * Port of Accounted's src/app/(dashboard)/chat/__tests__/layout.test.ts and pages.test.ts.
 *
 * Their environment cases (which value of ASSISTANT_CHAT_ENABLED is off, the companies that keep the chat, the last
 * day) are the API's: services/api's tests/platform/test_env_switches.py on the switch and
 * tests/agent/test_chat_switch_context.py on what GET /dashboard/context answers from it. Here the pages get that
 * answer. The signed-out visitor's login redirect is the `_app` layout's, which renders no page then.
 */
const mocks = vi.hoisted(() => ({
  context: vi.fn(),
  apiFetch: vi.fn(),
  replace: vi.fn(),
  query: "",
  id: "11111111-1111-4111-8111-111111111111",
  sidebar: vi.fn(),
  replaced: vi.fn(),
  starter: vi.fn(),
  conversation: vi.fn(),
}));
vi.mock("@/lib/dashboard/use-dashboard-context", () => ({
  useDashboardContext: () => mocks.context(),
}));
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch: mocks.apiFetch }));
vi.mock("@/lib/navigation/redirect", async () => {
  const { useEffect } = await import("react");
  return {
    useReplaceRedirect: (to: string | null | undefined) => {
      useEffect(() => {
        if (to) mocks.replace(to);
      }, [to]);
    },
  };
});
vi.mock("@/lib/navigation/use-search-params", () => ({
  useSearchParams: () => new URLSearchParams(mocks.query),
}));
vi.mock("@tanstack/react-router", async (original) => ({
  ...(await original<typeof import("@tanstack/react-router")>()),
  Outlet: () => <div>the page</div>,
}));
vi.mock("@/components/shell/DashboardLoading", () => ({
  DashboardLoading: () => <div>loading</div>,
}));
vi.mock("@/components/common/ListPageSkeleton", () => ({
  ListPageSkeleton: () => <div>loading</div>,
}));
vi.mock("@/components/agent/ChatSidebar", () => ({
  default: (props: unknown) => {
    mocks.sidebar(props);
    return <div>sidebar</div>;
  },
}));
vi.mock("@/components/agent/ChatEmptyState", () => ({
  default: () => <div>empty state</div>,
}));
vi.mock("@/components/agent/ChatReplaced", () => ({
  ChatReplaced: (props: unknown) => {
    mocks.replaced(props);
    return <div>replaced</div>;
  },
}));
vi.mock("@/components/agent/ChatNewStarter", () => ({
  default: (props: unknown) => {
    mocks.starter(props);
    return <div>starter</div>;
  },
}));
vi.mock("@/components/agent/ChatConversationView", () => ({
  default: (props: unknown) => {
    mocks.conversation(props);
    return <div>conversation</div>;
  },
}));

const { Route: LayoutRoute } = await import("@/routes/_app/chat/route");
const { Route: IndexRoute } = await import("@/routes/_app/chat/index");
const { Route: NewRoute } = await import("@/routes/_app/chat/new");
const { Route: IntakeRoute } = await import("@/routes/_app/chat/intake");
const { Route: ConversationRoute } = await import("@/routes/_app/chat/$id");
// The router splits each page into its own chunk: load them before the first render.
for (const route of [
  LayoutRoute,
  IndexRoute,
  NewRoute,
  IntakeRoute,
  ConversationRoute,
]) {
  await (
    route.options.component as unknown as { preload?: () => Promise<void> }
  ).preload?.();
}
vi.spyOn(ConversationRoute, "useParams").mockImplementation(
  () => ({ id: mocks.id }) as never,
);

interface Shell {
  on?: boolean;
  until?: string | null;
  built?: boolean;
  tools?: boolean;
}

/** GET /dashboard/context for company-1, as far as the chat reads it. */
function shell({ on, until, built = true, tools = true }: Shell = {}) {
  mocks.context.mockReturnValue({
    shell: "company",
    companyId: "company-1",
    assistantAvailable: tools,
    agentIdentity: { displayName: "Anna", avatarId: null, isVerified: built },
    companyContext: { assistantChatEnabled: on, assistantChatUntil: until },
  } as unknown as DashboardContext);
}

const answer = (data: unknown, status = 200) =>
  Promise.resolve(new Response(JSON.stringify({ data }), { status }));

/** GET /agent/conversations/{id}: one conversation in `companyId`, or 404 for null. */
function serveConversation(
  intentId: string | null,
  values: Record<string, unknown> = {},
) {
  mocks.apiFetch.mockImplementation(() =>
    intentId === null
      ? answer(null, 404)
      : answer({
          conversation: {
            id: mocks.id,
            company_id: "company-1",
            intent_id: intentId,
            context_ref: null,
            title: null,
            ...values,
          },
          messages: [{ role: "user", content: "Hej" }],
          staged_operations: [{ id: "op-1", operation_type: "create_invoice" }],
        }),
  );
}

class Catch extends Component<{ children: ReactNode }, { thrown: unknown }> {
  state = { thrown: null };
  static getDerivedStateFromError(thrown: unknown) {
    return { thrown };
  }
  render() {
    const { thrown } = this.state;
    if (!thrown) return this.props.children;
    return <div>{isNotFound(thrown) ? "not found" : "error"}</div>;
  }
}

function mount(route: { options: { component?: unknown } }): HTMLElement {
  const Page = route.options.component as ComponentType;
  return render(
    <IntlProvider locale="sv" messages={sv}>
      <QueryClientProvider
        client={
          new QueryClient({ defaultOptions: { queries: { retry: false } } })
        }
      >
        <Catch>
          <Page />
        </Catch>
      </QueryClientProvider>
    </IntlProvider>,
  ).container;
}

const shows = (page: HTMLElement, text: string) =>
  waitFor(() => expect(page.textContent).toBe(text));

beforeEach(() => {
  vi.clearAllMocks();
  mocks.query = "";
  mocks.apiFetch.mockImplementation(() => answer([]));
  shell();
  vi.spyOn(console, "error").mockImplementation(() => {});
});
afterEach(cleanup);

describe("ChatLayout", () => {
  // No agent at all and a build started but never confirmed are one answer of the API: agentIdentity.isVerified.
  it("sends a company without a built agent to Koppla en agent, not to Hem and not to the removed build", async () => {
    shell({ built: false });
    const page = mount(LayoutRoute);
    expect(mocks.replace.mock.calls).toEqual([["/settings/api"]]);
    expect(page.textContent).toBe("");
    expect(mocks.apiFetch).not.toHaveBeenCalled();
  });

  it("renders the chat once the agent is built", async () => {
    const row = { id: "c-1" };
    mocks.apiFetch.mockImplementation(() => answer([row]));
    const page = mount(LayoutRoute);
    await shows(page, "sidebarthe page");
    expect(mocks.replace).not.toHaveBeenCalled();
    expect(mocks.apiFetch).toHaveBeenCalledTimes(1);
    expect(mocks.apiFetch.mock.calls[0][0]).toBe(
      "/agent/conversations?limit=100",
    );
    expect(mocks.sidebar).toHaveBeenLastCalledWith({
      initialConversations: [row],
      renderedAt: expect.any(Number),
    });
  });

  it("is an empty list where the conversations cannot be read", async () => {
    mocks.apiFetch.mockImplementation(() => answer(null, 500));
    await shows(mount(LayoutRoute), "sidebarthe page");
    expect(mocks.sidebar).toHaveBeenLastCalledWith({
      initialConversations: [],
      renderedAt: expect.any(Number),
    });
  });
});

describe("ChatLayout with the chat switched off", () => {
  it("does not lead a company without an agent anywhere: the page is shown as it is", () => {
    shell({ on: false, built: false });
    expect(mount(LayoutRoute).textContent).toBe("the page");
    expect(mocks.replace).not.toHaveBeenCalled();
  });

  it("draws no sidebar for a company with a built agent either, and does not read the conversation list", () => {
    shell({ on: false });
    expect(mount(LayoutRoute).textContent).toBe("the page");
    expect(mocks.apiFetch).not.toHaveBeenCalled();
    expect(mocks.sidebar).not.toHaveBeenCalled();
    expect(mocks.replace).not.toHaveBeenCalled();
  });

  it("is the chat as before for a company that keeps it", async () => {
    shell({ on: true, until: "2099-01-31" });
    await shows(mount(LayoutRoute), "sidebarthe page");
    expect(mocks.apiFetch).toHaveBeenCalledTimes(1);
  });
});

describe.each([
  ["not said", undefined, undefined],
  ["on", true, null],
  ["on for a company that keeps it", true, "2099-01-31"],
])("the /chat pages with the chat %s: as before", (_name, on, until) => {
  beforeEach(() => shell({ on, until }));

  it("opens the start page, a new conversation and a conversation", async () => {
    expect(mount(IndexRoute).textContent).toBe("empty state");
    expect(mount(NewRoute).textContent).toBe("starter");
    serveConversation("general.help");
    await shows(mount(ConversationRoute), "conversation");
    expect(mocks.replace).not.toHaveBeenCalled();
  });

  it("still opens a conversation the removed interview left behind", async () => {
    serveConversation("onboarding.intake");
    await shows(mount(ConversationRoute), "conversation");
    expect(mocks.replace).not.toHaveBeenCalled();
  });

  it("sends the old interview address to the start page", () => {
    mount(IntakeRoute);
    expect(mocks.replace.mock.calls).toEqual([["/chat"]]);
  });

  it("leaves the built-assistant gate to the chat layout: no page asks for a built agent", async () => {
    shell({ on, until, built: false });
    expect(mount(IndexRoute).textContent).toBe("empty state");
    expect(mount(NewRoute).textContent).toBe("starter");
    serveConversation("general.help");
    await shows(mount(ConversationRoute), "conversation");
    expect(mocks.replace).not.toHaveBeenCalled();
  });

  it("answers a conversation that does not exist with not found", async () => {
    serveConversation(null);
    await shows(mount(ConversationRoute), "not found");
  });
});

describe("the /chat pages with the chat switched off", () => {
  beforeEach(() => shell({ on: false, until: null }));

  it("shows on the start page what replaced the chat, with no day while none is set", () => {
    expect(mount(IndexRoute).textContent).toBe("replaced");
    expect(mocks.replaced).toHaveBeenLastCalledWith({ until: null });
    expect(mocks.replace).not.toHaveBeenCalled();
  });

  it("names the last day on that page when one is set", () => {
    shell({ on: false, until: "2099-01-31" });
    mount(IndexRoute);
    expect(mocks.replaced).toHaveBeenLastCalledWith({ until: "2099-01-31" });
  });

  it("sends a new conversation to the start page, whatever intent the link names", () => {
    for (const query of ["", "intent=onboarding.intake&prompt=Hej"]) {
      mocks.query = query;
      mocks.replace.mockClear();
      expect(mount(NewRoute).textContent).toBe("");
      expect(mocks.replace.mock.calls).toEqual([["/chat"]]);
    }
    expect(mocks.starter).not.toHaveBeenCalled();
  });

  it.each([
    "general.help",
    "verifikation.draft",
    "transaction.categorization",
    "onboarding.intake",
    // A conversation that does not exist leads there too.
    null,
  ])(
    "sends a %s conversation to the start page, built agent or not, and reads nothing before it leaves",
    (intentId) => {
      for (const built of [true, false]) {
        shell({ on: false, built });
        serveConversation(intentId);
        mocks.replace.mockClear();
        expect(mount(ConversationRoute).textContent).toBe("");
        expect(mocks.replace.mock.calls).toEqual([["/chat"]]);
      }
      expect(mocks.apiFetch).not.toHaveBeenCalled();
    },
  );

  it("sends the old interview address to the start page, never into the build", () => {
    for (const built of [true, false]) {
      shell({ on: false, built });
      mount(IntakeRoute);
    }
    expect(mocks.replace.mock.calls).toEqual([["/chat"], ["/chat"]]);
  });
});

describe("/chat/new, the intent and the prompt of the address", () => {
  const starterFor = (query: string) => {
    mocks.query = query;
    mount(NewRoute);
    return mocks.starter.mock.lastCall?.[0];
  };

  it("starts the intent the address names, with its prompt", () => {
    expect(starterFor("intent=%20vat.review%20&prompt=Hej%20d%C3%A5")).toEqual({
      intentId: "vat.review",
      seedUserMessage: "Hej då",
    });
  });

  it("falls back to general help for none, an unknown or a repeated intent", () => {
    for (const query of [
      "",
      "intent=%20",
      "intent=no.such.intent",
      "intent=vat.review&intent=vat.review",
    ]) {
      expect(starterFor(query), query).toEqual({
        intentId: "general.help",
        seedUserMessage: "",
      });
    }
  });

  it("gives the prompt to general help where the deployment cannot run the tool loop", () => {
    shell({ tools: false });
    expect(starterFor("intent=vat.review&prompt=Hej")).toEqual({
      intentId: "general.help",
      seedUserMessage: "Hej",
    });
  });
});

describe("/chat/$id, what the view is handed", () => {
  it("hands over the row, the messages and the proposals, an untitled one named by its intent", async () => {
    serveConversation("vat.review", { context_ref: "vat:2026-Q3" });
    await shows(mount(ConversationRoute), "conversation");
    expect(mocks.apiFetch.mock.calls[0][0]).toBe(
      `/agent/conversations/${mocks.id}`,
    );
    expect(mocks.conversation).toHaveBeenLastCalledWith({
      conversationId: mocks.id,
      intentId: "vat.review",
      contextRef: "vat:2026-Q3",
      title: sv.agent_chat.intent_vat_review,
      rawMessages: [{ role: "user", content: "Hej" }],
      stagedOperations: [{ id: "op-1", operation_type: "create_invoice" }],
    });
  });

  it("keeps the title a conversation has", async () => {
    serveConversation("vat.review", { title: "Momsen för Q3" });
    await shows(mount(ConversationRoute), "conversation");
    expect(mocks.conversation.mock.lastCall?.[0].title).toBe("Momsen för Q3");
  });

  it("answers a conversation of another company with not found", async () => {
    serveConversation("general.help", { company_id: "company-2" });
    await shows(mount(ConversationRoute), "not found");
  });

  it("fails loudly when the read fails: open proposals are never silently hidden", async () => {
    mocks.apiFetch.mockImplementation(() => answer(null, 500));
    await shows(mount(ConversationRoute), "error");
  });
});
