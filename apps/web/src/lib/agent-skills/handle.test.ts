import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";
import { AUTHOR_HANDLE, isReservedHandle } from "./handle";

const API = readFileSync(
  resolve(
    __dirname,
    "../../../../../services/api/src/api/agent/skills/validation.py",
  ),
  "utf8",
);

describe("the share form's handle", () => {
  it("follows the API's pattern", () => {
    expect(API.match(/^AUTHOR_HANDLE = r"(.*)"$/m)?.[1]).toBe(
      AUTHOR_HANDLE.source,
    );
    expect(API.match(/^_OWN_NAME = js_re\(r"(.*)"\)$/m)?.[1]).toBe(
      "^(fortknox|accounted|gnubok)(-|$)",
    );
  });

  it("refuses every handle the API reserves, and the product's own names", () => {
    const reserved = API.match(
      /^RESERVED_HANDLES = frozenset\(\n([\s\S]*?)^\)/m,
    )?.[1].match(/"[^"]+"/g);
    expect(reserved?.length).toBeGreaterThan(20);
    for (const name of reserved ?? [])
      expect(isReservedHandle(JSON.parse(name)), name).toBe(true);
    expect(isReservedHandle("Fortknox-team")).toBe(true);
    expect(isReservedHandle("fortknoxen")).toBe(false);
    expect(isReservedHandle("anna")).toBe(false);
  });
});
