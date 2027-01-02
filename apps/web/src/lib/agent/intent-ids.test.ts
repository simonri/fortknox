import { readdirSync, readFileSync } from "node:fs";
import { join, resolve } from "node:path";
import { describe, expect, it } from "vitest";
import { CHAT_INTENT_ID } from "./ask/persist";
import { INTENT_IDS, isIntentId } from "./intent-ids";

const INTENTS = resolve(
  __dirname,
  "../../../../../services/api/src/api/agent/intents",
);

/** The Python registry's ids in its order: each name of INTENTS, and the id of the module that defines it. */
function registryIds(): string[] {
  const idOf = new Map<string, string>();
  for (const file of readdirSync(INTENTS).filter((f) => f.endsWith(".py"))) {
    const id = readFileSync(join(INTENTS, file), "utf8").match(
      /^ {2}id="([^"]+)",$/m,
    )?.[1];
    if (id) idOf.set(file.replace(/\.py$/, ""), id);
  }
  const table = readFileSync(join(INTENTS, "registry.py"), "utf8").match(
    /^INTENTS: .* = \(\n([\s\S]*?)^\)/m,
  )?.[1];
  return (table ?? "")
    .split("\n")
    .map((line) => line.trim().replace(/,$/, ""))
    .filter(Boolean)
    .map((name) => idOf.get(name) ?? `no id for ${name}`);
}

describe("INTENT_IDS", () => {
  it("are the ids of the API's registry, in its order", () => {
    expect(INTENT_IDS).toEqual(registryIds());
  });

  it("knows its own ids and no other", () => {
    expect(isIntentId(CHAT_INTENT_ID)).toBe(true);
    for (const id of ["onboarding.intake", "no.such.intent", "", "toString"]) {
      expect(isIntentId(id), id).toBe(false);
    }
  });
});
