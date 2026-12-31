import { readFileSync } from "node:fs";
import path from "node:path";
import { gunzipSync } from "node:zlib";
import { describe, expect, it } from "vitest";
import {
  type FieldDef,
  primaryFields,
  SCHEMAS,
  schemaForType,
} from "@/lib/documents/extract/schemas";

/** The web's schemas against the Node recordings the API's port is held to (tests/parity/documents). */
function recorded<A, R>(name: string): { args: A; result: R }[] {
  const file = path.resolve(
    __dirname,
    "../../../../../../services/api/src/api/tests/parity/documents",
    `${name}.expected.json.gz`,
  );
  return JSON.parse(gunzipSync(readFileSync(file)).toString("utf8")).cases;
}

describe("extraction schemas", () => {
  it("has the recorded fields of every schema, with their kind and whether they are required", () => {
    const [{ result }] = recorded<
      [],
      Record<string, { schemaType: string; fields: FieldDef[] }>
    >("extract_schemas");
    const expected = Object.fromEntries(
      Object.entries(result).map(([type, def]) => [
        type,
        {
          schemaType: def.schemaType,
          fields: def.fields.map(({ name, kind, required }) =>
            required ? { name, kind, required } : { name, kind },
          ),
        },
      ]),
    );
    expect(SCHEMAS).toEqual(expected);
  });

  it.each(
    recorded<[string | null], { schemaType: string; primary: string[] }>(
      "extract_schema_views",
    ).map(({ args, result }) => [args[0], result] as const),
  )("reads %s with the recorded schema and primary fields", (type, result) => {
    const def = schemaForType(type);
    expect(def.schemaType).toBe(result.schemaType);
    expect([...primaryFields(def)]).toEqual(result.primary);
  });
});
