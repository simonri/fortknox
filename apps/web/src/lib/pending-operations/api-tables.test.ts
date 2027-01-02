import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";
import { FIXABLE_REFUSALS } from "./fixable-refusals";
import { OPERATION_RISK_TIERS, WEB_ONLY_APPROVAL_TYPES } from "./risk-tiers";

/** The browser's copies of two tables the API approves by hold what the API's own hold. */
const AGENT = resolve(__dirname, "../../../../../services/api/src/api/agent");
/** The source from `start` to the first line that is only `end`. */
function table(file: string, start: string, end: string): string {
  const source = readFileSync(resolve(AGENT, file), "utf8");
  const from = source.indexOf(`\n${start}`);
  return source.slice(from, source.indexOf(`\n${end}\n`, from));
}

describe("the API's approval tables", () => {
  it("gives every operation type the same risk tier", () => {
    const api = [
      ...table("risk_tiers.py", "OPERATION_RISK_TIERS", ")").matchAll(
        /^ {4}"(\w+)": "(\w+)",$/gm,
      ),
    ].map(([, type, tier]) => [type, tier]);
    expect(api.length).toBeGreaterThan(100);
    expect(Object.fromEntries(api)).toEqual(OPERATION_RISK_TIERS);
  });

  it("names the same types only a person may approve", () => {
    const api = table("risk_tiers.py", "WEB_ONLY_APPROVAL_TYPES", ")").match(
      /"\w+"/g,
    );
    expect(api?.map((type) => JSON.parse(type)).sort()).toEqual(
      [...WEB_ONLY_APPROVAL_TYPES].sort(),
    );
  });

  it("lists the same fixable refusals, for the same types", () => {
    const api = [
      ...table("pending/fixable_refusals.py", "FIXABLE_REFUSALS", "}").matchAll(
        /^ {2}"(\w+)": FixableRefusal\((None|\([^)]*\))/gm,
      ),
    ].map(([, code, types]) => [
      code,
      types === "None" ? "any" : (types.match(/\w+/g) ?? []),
    ]);
    expect(Object.fromEntries(api)).toEqual(
      Object.fromEntries(
        Object.entries(FIXABLE_REFUSALS).map(([code, fix]) => [
          code,
          fix.operationTypes,
        ]),
      ),
    );
  });
});
