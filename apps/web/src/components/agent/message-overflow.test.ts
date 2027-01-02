/**
 * Chat messages stay inside their bubble: a pasted link or a long reference
 * breaks instead of running past the bubble, and a markdown table in an
 * answer scrolls in its own box instead of widening the conversation.
 *
 * Port of Accounted's src/components/agent/__tests__/message-overflow.test.ts. Each case waits, skipped, until the
 * chunk that ports its subject closes (routes/_app/-source-pins.ts).
 */
import { describe, expect, it } from "vitest";
import { subjectSource, waitingFor } from "@/routes/_app/-source-pins";

const waits = (subject: string, owner: string) =>
  waitingFor({ [subject]: owner }).length > 0;

describe("chat message overflow", () => {
  it.skipIf(waits("components/agent/AgentChat.tsx", "agent.web.02"))(
    "the /chat and panel bubbles break long words",
    () => {
      expect(subjectSource("components/agent/AgentChat.tsx")).toContain(
        '"max-w-[85%] break-words rounded-lg px-4 py-3 text-sm leading-6"',
      );
    },
  );

  it.skipIf(waits("components/agent/AskConsole.tsx", "agent.web.03"))(
    "the ask console breaks long words in both the question and the answer",
    () => {
      const src = subjectSource("components/agent/AskConsole.tsx");
      expect(src).toContain("max-w-[85%] break-words rounded-lg bg-secondary");
      expect(src).toMatch(
        /cn\(\s*"max-w-\[88%\] break-words",\s*ANSWER_PROSE,?\s*\)/,
      );
    },
  );

  it.skipIf(waits("components/agent/MarkdownMessage.tsx", "agent.web.03"))(
    "markdown tables render inside a horizontal scroller",
    () => {
      const src = subjectSource("components/agent/MarkdownMessage.tsx");
      expect(src).toContain("table: MarkdownTable");
      expect(src).toMatch(
        /<div className="overflow-x-auto">\s*<table>\{children\}<\/table>/,
      );
    },
  );
});
