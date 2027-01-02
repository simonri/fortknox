// @vitest-environment jsdom
/**
 * workspace.web.02: Accounted tests what the panel draws, not what it sends. Here a question goes from the floating
 * button through the docked panel to POST /support/ask, and the streamed answer, its rating and the hand-off come back.
 */
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/lib/navigation/use-search-params", () => ({
  usePathname: () => "/invoices",
}));
// The button's X re-reads the dashboard after a save; no test here hides it.
vi.mock("@/lib/navigation/app-router", () => ({
  useAppRouter: () => ({ refresh: vi.fn() }),
}));

import {
  type CompanyContextValue,
  CompanyProvider,
} from "@/contexts/CompanyContext";
import { clearSupportAskSession } from "@/lib/support/assistant-session";
import type { SupportStreamEvent } from "@/lib/support/assistant-stream";
import { closeSupportDock } from "@/lib/support/dock";
import sv from "@/messages/sv.json";
import { SupportDock } from "./SupportDock";

const t = sv.support_link;
const CONVERSATION = "11111111-2222-4333-8444-555555555555";

interface Sent {
  path: string;
  body: Record<string, unknown>;
}
let sent: Sent[] = [];
let stream: ReadableStreamDefaultController<Uint8Array>;
let refusal: Response | null = null;

async function emit(...events: SupportStreamEvent[]) {
  await act(async () => {
    for (const event of events)
      stream.enqueue(new TextEncoder().encode(`${JSON.stringify(event)}\n`));
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
}

async function end() {
  await act(async () => {
    stream.close();
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
}

async function openPanel() {
  render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <CompanyProvider
        value={
          {
            company: { id: "company-1" },
            supportAssistant: true,
          } as CompanyContextValue
        }
      >
        <SupportDock />
      </CompanyProvider>
    </IntlProvider>,
  );
  fireEvent.click(screen.getByRole("button", { name: t.ask_fab }));
  return screen.findByPlaceholderText(t.ask_placeholder);
}

async function ask(question: string) {
  const box = screen.getByPlaceholderText(t.ask_placeholder);
  fireEvent.change(box, { target: { value: question } });
  const before = sent.length;
  fireEvent.keyDown(box, { key: "Enter" });
  await waitFor(() => expect(sent.length).toBe(before + 1));
}

beforeEach(() => {
  sent = [];
  refusal = null;
  vi.stubGlobal(
    "matchMedia",
    vi.fn(() => ({
      matches: true,
      addEventListener: () => {},
      removeEventListener: () => {},
    })),
  );
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      sent.push({
        path: new URL(request.url).pathname,
        body: await request.json(),
      });
      if (refusal) return refusal;
      if (!request.url.endsWith("/support/ask"))
        return new Response("{}", { status: 404 });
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
  closeSupportDock();
  clearSupportAskSession();
  vi.unstubAllGlobals();
});

describe("a question in the docked panel", () => {
  it("is sent with its page, and the answer replaces what was streamed before it", async () => {
    await openPanel();
    expect(screen.queryByRole("button", { name: t.ask_fab })).toBeNull();
    await ask("Var skapar jag en faktura?");
    expect(sent[0]).toEqual({
      path: "/support/ask",
      body: {
        question: "Var skapar jag en faktura?",
        conversation_id: null,
        route: "/invoices",
        locale: "sv",
      },
    });
    expect(screen.getByText(t.ask_activity_thinking)).toBeTruthy();

    await emit(
      { type: "start", conversation_id: CONVERSATION },
      { type: "text", delta: "Jag kollar sidan" },
    );
    expect(screen.getByText("Jag kollar sidan")).toBeTruthy();
    await emit({ type: "tools", names: ["read_page"] });
    expect(screen.queryByText("Jag kollar sidan")).toBeNull();
    expect(screen.getByText(t.ask_activity_app)).toBeTruthy();
    await emit({ type: "done", answer: "Under Fakturor.", handoff: null });
    await end();
    expect(await screen.findByText("Under Fakturor.")).toBeTruthy();

    await ask("Och en offert?");
    expect(sent[1]?.body.conversation_id).toBe(CONVERSATION);
    await end();
    expect((await screen.findByRole("alert")).textContent).toBe(
      t.ask_interrupted,
    );
  });

  it("shows the refusal the server gave", async () => {
    refusal = new Response(
      JSON.stringify({
        error: { code: "X", message: "Du har nått dagens gräns." },
      }),
      { status: 429 },
    );
    await openPanel();
    await ask("Hej?");
    expect((await screen.findByRole("alert")).textContent).toBe(
      "Du har nått dagens gräns.",
    );
  });

  it("rates an answer once, and sends the conversation on to a person", async () => {
    await openPanel();
    await ask("Knappen saknas.");
    await emit(
      { type: "start", conversation_id: CONVERSATION },
      {
        type: "done",
        answer: "Supporten kan titta på det.",
        handoff: { reason: "problem_report", summary: "Knappen saknas." },
      },
    );
    await end();
    const good = await screen.findByRole("button", { name: t.ask_good_answer });
    fireEvent.click(good);
    fireEvent.click(good);
    await waitFor(() => expect(sent).toHaveLength(2));
    expect(sent[1]).toEqual({
      path: "/agent/feedback",
      body: {
        conversation_id: CONVERSATION,
        sentiment: "positive",
        message_index: 0,
      },
    });
    expect(good.getAttribute("aria-pressed")).toBe("true");

    fireEvent.click(
      screen.getByRole("button", { name: t.ask_send_to_support }),
    );
    const message = (await screen.findByPlaceholderText(
      t.placeholder,
    )) as HTMLTextAreaElement;
    expect(message.value).toContain(t.handoff_heading);
    expect(message.value).toContain("Supporten kan titta på det.");
    expect(message.value).toContain("/invoices");
  });

  it("starts over with a new conversation", async () => {
    await openPanel();
    await ask("Ett?");
    await emit(
      { type: "start", conversation_id: CONVERSATION },
      { type: "done", answer: "Svar ett.", handoff: null },
    );
    await end();
    fireEvent.click(
      await screen.findByRole("button", { name: t.ask_start_over }),
    );
    expect(screen.queryByText("Svar ett.")).toBeNull();
    await ask("Två?");
    expect(sent[1]?.body.conversation_id).toBeNull();
  });
});
