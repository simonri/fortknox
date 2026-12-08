import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";
import {
  ACCOUNTED_ENABLED_IDS,
  ENABLED_EXTENSION_IDS,
  KNOWN_EXTENSION_IDS,
  parseEnabledExtensionIds,
} from "./enabled-extensions";

// The API's api.integrations.catalog spells the same two lists; the web build and the API read one variable.
const CATALOG_PY = resolve(
  __dirname,
  "../../../../../services/api/src/api/integrations/catalog.py",
);

function pythonTuple(name: string): string[] {
  const source = readFileSync(CATALOG_PY, "utf8");
  const match = source.match(
    new RegExp(`^${name}: tuple\\[str, \\.\\.\\.\\] = \\(([^)]*)\\)`, "m"),
  );
  if (!match) throw new Error(`${name} not found in catalog.py`);
  return [...match[1].matchAll(/"([^"]+)"/g)].map((m) => m[1]);
}

describe("parseEnabledExtensionIds", () => {
  it("enables the set Accounted shipped when the variable is unset", () => {
    expect(parseEnabledExtensionIds(undefined)).toEqual(ACCOUNTED_ENABLED_IDS);
    expect(ACCOUNTED_ENABLED_IDS).toHaveLength(16);
  });

  it("enables nothing for the core-only build", () => {
    expect(parseEnabledExtensionIds("")).toEqual([]);
    expect(parseEnabledExtensionIds(" , ")).toEqual([]);
  });

  it("selects ids in config order, trimmed and without duplicates", () => {
    expect(parseEnabledExtensionIds("tic, bolagsverket,tic")).toEqual([
      "tic",
      "bolagsverket",
    ]);
  });

  it("refuses an id the schema does not list", () => {
    expect(() => parseEnabledExtensionIds("tic,nope")).toThrow(
      'Unknown extension ID "nope" in FORTKNOX_INTEGRATIONS_ENABLED. Available IDs: arcim-migration, bolagsverket,',
    );
  });

  it("builds ENABLED_EXTENSION_IDS from the build's variable", () => {
    expect([...ENABLED_EXTENSION_IDS]).toEqual(
      parseEnabledExtensionIds(import.meta.env.FORTKNOX_INTEGRATIONS_ENABLED),
    );
  });

  it("lists the same ids as the API's catalog", () => {
    expect(KNOWN_EXTENSION_IDS).toEqual(pythonTuple("KNOWN_EXTENSION_IDS"));
    expect(ACCOUNTED_ENABLED_IDS).toEqual(pythonTuple("ACCOUNTED_ENABLED_IDS"));
  });
});
