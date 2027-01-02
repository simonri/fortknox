import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";
import {
  AGENTS,
  CHECKABLE_CONNECTIONS,
  COMMUNITY_OPEN,
  OWN_AGENT_KNOWLEDGE,
} from "./agents";

const API = readFileSync(
  resolve(
    __dirname,
    "../../../../../services/api/src/api/agent/skills/agents.py",
  ),
  "utf8",
);

/** The packs' constants (_VAT and the others). */
const PACKS = Object.fromEntries(
  [...API.matchAll(/^(_[A-Z_]+): Final = "([^"]+)"$/gm)].map(([, k, v]) => [
    k,
    v,
  ]),
);

/** The strings of a Python tuple, constants resolved. */
function tuple(source: string): string[] {
  return [...source.matchAll(/"([^"]+)"|(_[A-Z_]+)/g)].map(
    ([, text, name]) => text ?? PACKS[name],
  );
}

describe("the browser's copy of the API's agents", () => {
  it("COMMUNITY_OPEN is the API's switch", () => {
    expect(API.match(/^COMMUNITY_OPEN = (True|False)$/m)?.[1]).toBe(
      COMMUNITY_OPEN ? "True" : "False",
    );
  });

  it("gives every agent the same knowledge, connections and facts", () => {
    const api = [
      ...API.matchAll(
        /^ {2}"([\w-]+)": AgentDefinition\(\n([\s\S]*?)^ {2}\),$/gm,
      ),
    ].map(([, id, body]) => {
      const field = (name: string) =>
        tuple(
          body.match(
            new RegExp(`^ {4}${name}=\\(([\\s\\S]*?)\\),$`, "m"),
          )?.[1] ?? "missing",
        );
      return [
        id,
        {
          knowledge: field("knowledge"),
          connections: field("connections"),
          facts: field("facts"),
        },
      ];
    });
    expect(api).toHaveLength(10);
    expect(Object.fromEntries(api)).toEqual(AGENTS);
  });

  it("starts an own agent with the same knowledge, and checks the same connections", () => {
    expect(
      tuple(API.match(/^OWN_AGENT_KNOWLEDGE.*= \((.*)\)$/m)?.[1] ?? ""),
    ).toEqual(OWN_AGENT_KNOWLEDGE);
    expect(
      tuple(
        API.match(/^type CheckableConnection = Literal\[(.*)\]$/m)?.[1] ?? "",
      ),
    ).toEqual(CHECKABLE_CONNECTIONS);
  });
});
