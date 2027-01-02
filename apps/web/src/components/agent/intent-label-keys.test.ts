/**
 * crm#1356: the conversation page named an untitled thread from its own
 * Swedish list of four intents, and showed the raw id ("bokslut.step") for
 * the rest. It now reads the intent's name from the user's catalogue, keyed
 * by intent-label-keys.ts.
 *
 * Port of Accounted's src/components/agent/__tests__/intent-label-keys.test.ts. Its first case compares the Swedish
 * names with the sidebar's intentLabel (conversation-display.ts, agent.web.03), which closes it.
 */
import { describe, expect, it } from "vitest";
import { looksSwedish } from "@/i18n/looks-swedish";
import en from "@/messages/en.json";
import sv from "@/messages/sv.json";
import { INTENT_LABEL_KEYS, intentLabelKey } from "./intent-label-keys";

const svChat = sv.agent_chat as Record<string, string>;
const enChat = en.agent_chat as Record<string, string>;

describe("intentLabelKey", () => {
  const intents = [
    ...Object.keys(INTENT_LABEL_KEYS),
    "general.help",
    "no.such.intent",
    "toString",
  ];

  it("has a Swedish name for every intent", () => {
    expect(Object.keys(INTENT_LABEL_KEYS)).toHaveLength(9);
    for (const intent of intents) {
      expect(svChat[intentLabelKey(intent)], intent).toBeTruthy();
    }
  });

  it("names every intent in English", () => {
    for (const intent of intents) {
      const label = enChat[intentLabelKey(intent)];
      expect(label, intent).toBeTruthy();
      expect(looksSwedish(label), `${intent}: ${label}`).toBe(false);
    }
  });

  it("gives an unknown intent the general name, never its id", () => {
    expect(intentLabelKey("no.such.intent")).toBe("intent_general");
    expect(intentLabelKey("toString")).toBe("intent_general");
  });
});
