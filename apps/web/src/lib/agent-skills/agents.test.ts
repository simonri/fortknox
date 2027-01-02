import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { expect, it } from "vitest";
import { COMMUNITY_OPEN } from "./agents";

it("COMMUNITY_OPEN is the API's switch", () => {
  const source = readFileSync(
    resolve(
      __dirname,
      "../../../../../services/api/src/api/agent/skills/agents.py",
    ),
    "utf8",
  );
  expect(source.match(/^COMMUNITY_OPEN = (True|False)$/m)?.[1]).toBe(
    COMMUNITY_OPEN ? "True" : "False",
  );
});
