// @vitest-environment jsdom
/**
 * agent.web.02: Accounted has no component tests of the chat. These run it against the routes it calls (POST
 * /agent/invoke and its event stream, the proposals, the votes) and the in-sheet conversation list against its own.
 */
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import type { ComponentProps } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/components/auth/HrefLink", () => ({
  Link: ({ href, children }: ComponentProps<"a">) => (
    <a href={href}>{children}</a>
  ),
}));
vi.mock("./ApprovalCard", () => ({
  default: (props: { operationId: string; operationType?: string }) => (
    <div data-testid={`card-${props.operationId}`}>{props.operationType}</div>
  ),
}));

import {
  type CompanyContextValue,
  CompanyProvider,
} from "@/contexts/CompanyContext";
import sv from "@/messages/sv.json";
import AgentChat, {
  ANNOUNCEMENT_LIMIT,
  announceableAnswer,
  attachStagedOperations,
  normalizeStoredMessages,
} from "./AgentChat";
import AgentSessionList from "./AgentSessionList";

const CONVERSATION = "11111111-2222-4333-8444-555555555555";

interface Sent {
  method: string;
  path: string;
  body: Record<string, unknown> | null;
}
let sent: Sent[] = [];
let stream: ReadableStreamDefaultController<Uint8Array>;
let streamSignal: AbortSignal;
let refusals: Record<string, () => Response> = {};
let rows: Record<string, unknown>[] = [];

const settle = () => new Promise((resolve) => setTimeout(resolve, 0));

async function emitText(text: string) {
  await act(async () => {
    stream.enqueue(new TextEncoder().encode(text));
    await settle();
  });
}

const emit = (...events: Record<string, unknown>[]) =>
  emitText(events.map((event) => `${JSON.stringify(event)}\n`).join(""));

async function end() {
  await act(async () => {
    stream.close();
    await settle();
  });
}

function inCompany(
  element: React.ReactElement,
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

const resumed = (
  props: Partial<ComponentProps<typeof AgentChat>> = {},
  company: Partial<CompanyContextValue> = {},
) =>
  inCompany(
    <AgentChat
      intentId="general.help"
      initialConversationId={CONVERSATION}
      initialMessages={[
        { role: "user", text: "hur gick juli?" },
        { role: "assistant", text: "Juli gick bra." },
      ]}
      {...props}
    />,
    company,
  );

const sentTo = (path: string) => sent.filter((s) => s.path === path);

async function send(question: string) {
  const box = screen.getByPlaceholderText("Skriv din fråga…");
  fireEvent.change(box, { target: { value: question } });
  await act(async () => {
    fireEvent.keyDown(box, { key: "Enter" });
    await settle();
  });
  return box as HTMLTextAreaElement;
}

beforeEach(() => {
  sent = [];
  refusals = {};
  rows = [];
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
      if (refusals[path]) return refusals[path]();
      if (path === "/agent/conversations") return Response.json({ data: rows });
      if (path !== "/agent/invoke") return Response.json({ data: {} });
      streamSignal = request.signal;
      return new Response(
        new ReadableStream<Uint8Array>({
          start: (controller) => {
            stream = controller;
          },
        }),
        { headers: { "Content-Type": "application/x-ndjson" } },
      );
    }),
  );
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("a fresh chat", () => {
  it("fires the intent's first turn, and draws what the stream says", async () => {
    const onConversationIdChange = vi.fn();
    const onFirstTurnComplete = vi.fn();
    const onStatus = vi.fn();
    inCompany(
      <AgentChat
        intentId="vat.review"
        intentArgs={{ period: "2026-11" }}
        contextRef="/reports/vat"
        onConversationIdChange={onConversationIdChange}
        onFirstTurnComplete={onFirstTurnComplete}
        onStatus={onStatus}
      />,
    );
    await waitFor(() => expect(sentTo("/agent/invoke")).toHaveLength(1));
    expect(sentTo("/agent/invoke")[0]).toEqual({
      method: "POST",
      path: "/agent/invoke",
      body: {
        intent_id: "vat.review",
        intent_args: { period: "2026-11" },
        context_ref: "/reports/vat",
        conversation_id: null,
        user_message: "",
        user_message_hidden: false,
      },
    });
    await act(settle);

    await emit(
      { kind: "conversation", conversation_id: CONVERSATION },
      { kind: "text_delta", delta: "Jag kollar." },
    );
    await emit({
      kind: "tool_use",
      tool_use_id: "t1",
      name: "gnubok_get_vat_report",
    });
    expect(onConversationIdChange).toHaveBeenCalledWith(CONVERSATION);
    expect(onFirstTurnComplete).not.toHaveBeenCalled();
    expect(screen.getByText("Hämtar momsrapport…")).toBeTruthy();
    expect(onStatus).toHaveBeenCalledWith({
      type: "step",
      label: "Hämtar momsrapport…",
    });

    // A line cut in two by the network, and one that is not JSON.
    await emitText('inte json\n{"kind":"text_delta","del');
    await emitText('ta":"Momsen"}\n');
    await emit(
      { kind: "text_delta", delta: " stämmer." },
      {
        kind: "staged_operation",
        tool_use_id: "t2",
        tool_name: "gnubok_create_voucher",
        staged: { operation_id: "op-1", risk_level: "low", message: "Bok" },
      },
      { kind: "turn_complete" },
    );
    await end();

    // One paragraph break after the tool, none between the deltas.
    expect(
      screen.getByText(/Jag kollar\./, { selector: "p" }).textContent,
    ).toBe("Jag kollar.\n\nMomsen stämmer.");
    expect(screen.getByTestId("card-op-1")).toBeTruthy();
    expect(onFirstTurnComplete).toHaveBeenCalledExactlyOnceWith(CONVERSATION);
    expect(onStatus).toHaveBeenLastCalledWith({ type: "turn_end" });
  });

  it("sends a seeded question as the person's own", async () => {
    inCompany(
      <AgentChat intentId="general.help" seedUserMessage=" Hur gick juli? " />,
    );
    await waitFor(() => expect(sentTo("/agent/invoke")).toHaveLength(1));
    expect(sentTo("/agent/invoke")[0].body).toMatchObject({
      user_message: "Hur gick juli?",
    });
    expect(screen.getByText("Hur gick juli?")).toBeTruthy();
  });

  it("asks nothing and offers no composer where the assistant cannot run", async () => {
    inCompany(<AgentChat intentId="general.help" />, {
      assistantAvailable: false,
    });
    await act(settle);
    expect(sent).toEqual([]);
    expect(screen.queryByPlaceholderText("Skriv din fråga…")).toBeNull();
    expect(screen.getByText(sv.agent_chat.assistant_unavailable)).toBeTruthy();
  });
});

describe("a resumed chat", () => {
  it("waits for the person, then sends in the same conversation", async () => {
    resumed();
    await act(settle);
    expect(sent).toEqual([]);

    await send("och augusti?");
    expect(sentTo("/agent/invoke")[0].body).toMatchObject({
      conversation_id: CONVERSATION,
      user_message: "och augusti?",
    });
  });

  it("hands the text back with the server's own words when the turn was refused", async () => {
    refusals["/agent/invoke"] = () =>
      Response.json(
        {
          error: {
            code: "AGENT_RATE_LIMITED",
            message: "Du har ställt många frågor. Vänta en stund.",
            message_en: "Too many questions. Wait a while.",
          },
        },
        { status: 429 },
      );
    resumed();
    const box = await send("och augusti?");
    await waitFor(() => expect(box.value).toBe("och augusti?"));
    expect(screen.getAllByText("och augusti?")).toEqual([box]);
    expect(
      screen.getByText("Du har ställt många frågor. Vänta en stund."),
    ).toBeTruthy();
  });

  it("says so when the stream ends with no answer", async () => {
    resumed();
    await send("och augusti?");
    await emit({ kind: "text_delta", delta: "Augusti" });
    await end();
    expect(
      screen.getByText(
        "Anslutningen bröts innan svaret blev klart. Försök igen.",
      ),
    ).toBeTruthy();
  });

  it("stops the turn and marks the half answer", async () => {
    resumed();
    await send("och augusti?");
    await emit({ kind: "text_delta", delta: "Augusti gick" });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Avbryt" }));
      await settle();
    });
    expect(streamSignal.aborted).toBe(true);
    expect(screen.getByText("Augusti gick")).toBeTruthy();
    expect(
      screen.getByText("Avbrutet. Det som hann skrivas står kvar."),
    ).toBeTruthy();
    expect(screen.queryByText(/Anslutningen bröts/)).toBeNull();
  });

  it("starts the answer over from the snapshot when the model stream restarts", async () => {
    resumed();
    await send("och augusti?");
    await emit(
      { kind: "reasoning_delta", delta: "Räknar" },
      { kind: "text_delta", delta: "Halvt sva" },
      { kind: "tool_use", tool_use_id: "t9", name: "gnubok_get_kpi_report" },
      { kind: "stream_restart", assistant_text: "" },
    );
    expect(screen.getByText("Anslutningen bröts, försöker igen…")).toBeTruthy();
    expect(screen.queryByText("Halvt sva")).toBeNull();
    expect(screen.queryByText("Beräknar nyckeltal…")).toBeNull();
    await emit({ kind: "text_delta", delta: "Hela svaret" });
    expect(screen.getByText("Hela svaret")).toBeTruthy();
    expect(screen.queryByText(/försöker igen/)).toBeNull();
  });
});

describe("the answer's row", () => {
  const withProposal = () =>
    resumed({
      initialMessages: attachStagedOperations(
        [
          { role: "user", text: "boka hyran" },
          { role: "assistant", text: "Klart att godkänna." },
        ],
        [{ id: "op-1", operation_type: "create_voucher" }],
      ),
    });
  const reject = "/pending-operations/op-1/reject";

  it("withdraws the old proposal before asking again", async () => {
    withProposal();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Generera om/ }));
      await settle();
    });
    await waitFor(() => expect(sentTo("/agent/invoke")).toHaveLength(1));
    expect(sent.map((s) => s.path)).toEqual([reject, "/agent/invoke"]);
    expect(sent[0].body).toMatchObject({ rejection_category: "superseded" });
    expect(sent[1].body).toMatchObject({ user_message: "boka hyran" });
    expect(screen.queryByTestId("card-op-1")).toBeNull();
  });

  it("keeps the answer when the proposal could not be withdrawn", async () => {
    refusals[reject] = () => Response.json({}, { status: 500 });
    withProposal();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Generera om/ }));
      await settle();
    });
    await screen.findByText(/Kunde inte dra tillbaka det tidigare förslaget/);
    expect(sentTo("/agent/invoke")).toEqual([]);
    expect(screen.getByTestId("card-op-1").textContent).toBe("create_voucher");
  });

  it("clears the proposals nobody approved", async () => {
    withProposal();
    fireEvent.click(screen.getByText("Rensa förslag som inte godkänts"));
    await waitFor(() => expect(screen.queryByTestId("card-op-1")).toBeNull());
    expect(sent.map((s) => [s.method, s.path])).toEqual([
      ["POST", `/agent/conversations/${CONVERSATION}/reject-pending`],
    ]);
  });

  it("shows a vote as given only once the server took it", async () => {
    refusals["/agent/feedback"] = () => Response.json({}, { status: 500 });
    resumed();
    const up = screen.getByRole("button", { name: "Bra svar" });
    await act(async () => {
      fireEvent.click(up);
      await settle();
    });
    await waitFor(() => expect((up as HTMLButtonElement).disabled).toBe(false));
    expect(sentTo("/agent/feedback")[0].body).toEqual({
      conversation_id: CONVERSATION,
      sentiment: "positive",
    });
    expect(up.getAttribute("aria-pressed")).toBe("false");

    refusals = {};
    fireEvent.click(up);
    await waitFor(() => expect(up.getAttribute("aria-pressed")).toBe("true"));
  });
});

describe("normalizeStoredMessages", () => {
  it("keeps what was said, and leaves out tool results and hidden turns", () => {
    expect(
      normalizeStoredMessages([
        { role: "user", content: "mall", hidden: true },
        { role: "user", content: "hej" },
        { role: "tool", content: [{ type: "tool_result" }] },
        {
          role: "assistant",
          content: [
            { type: "text", text: "Jag " },
            { type: "tool_use", id: "t1", name: "gnubok_query_journal" },
            { type: "text", text: "svarar" },
          ],
        },
        { role: "assistant", content: null },
      ]),
    ).toEqual([
      { role: "user", text: "hej" },
      {
        role: "assistant",
        text: "Jag svarar",
        toolCalls: [
          { tool_use_id: "t1", name: "gnubok_query_journal", completed: true },
        ],
      },
    ]);
  });
});

describe("announceableAnswer", () => {
  it("reads a short answer, cuts a long one, and never calls a stopped one finished", () => {
    const answer = (text: string, interrupted = false) =>
      announceableAnswer([{ role: "assistant", text, interrupted }]);
    expect(answer(" Klart. ")).toBe("Klart.");
    expect(answer("a".repeat(ANNOUNCEMENT_LIMIT))).toHaveLength(
      ANNOUNCEMENT_LIMIT,
    );
    const long = answer("a".repeat(ANNOUNCEMENT_LIMIT + 1));
    expect(long).toHaveLength(ANNOUNCEMENT_LIMIT);
    expect(long.endsWith("… Svaret fortsätter i meddelandet.")).toBe(true);
    expect(answer("halvt", true)).toContain("Assistenten avbröts.");
    expect(announceableAnswer([])).toBe("Assistenten är klar.");
  });
});

describe("the in-sheet conversation list", () => {
  const row = (id: string, title: string | null) => ({
    id,
    intent_id: "bokslut.step",
    context_ref: null,
    title,
    pinned: false,
    archived: false,
    last_message_at: new Date().toISOString(),
    last_message_preview: null,
    created_at: new Date().toISOString(),
  });

  it("lists, searches, resumes and renames", async () => {
    rows = [row("c1", "Juli mot juni"), row("c2", null)];
    const onSelect = vi.fn();
    inCompany(<AgentSessionList onSelect={onSelect} />);
    fireEvent.click(await screen.findByText("Juli mot juni"));
    expect(onSelect).toHaveBeenCalledWith("c1");
    expect(screen.getByText("Idag")).toBeTruthy();
    expect(screen.getAllByText("Hjälp med bokslut").length).toBeGreaterThan(0);

    fireEvent.change(screen.getByPlaceholderText("Sök konversationer…"), {
      target: { value: "juli" },
    });
    expect(
      screen.queryByText("Hjälp med bokslut", { selector: ".font-medium" }),
    ).toBeNull();

    fireEvent.click(
      screen.getByRole("button", { name: "Byt namn på konversation" }),
    );
    const field = screen.getByLabelText("Nytt namn på konversationen");
    fireEvent.change(field, { target: { value: "Sommaren" } });
    fireEvent.blur(field);
    await waitFor(() =>
      expect(sent.at(-1)).toEqual({
        method: "PATCH",
        path: "/agent/conversations/c1",
        body: { title: "Sommaren" },
      }),
    );
  });

  it("says when it could not load, and reads again on Försök igen", async () => {
    refusals["/agent/conversations"] = () => new Response("", { status: 500 });
    inCompany(<AgentSessionList onSelect={() => {}} />);
    await screen.findByText("Kunde inte hämta konversationer.");
    refusals = {};
    fireEvent.click(screen.getByRole("button", { name: /Försök igen/ }));
    await screen.findByText("Inga konversationer ännu.");
  });
});
