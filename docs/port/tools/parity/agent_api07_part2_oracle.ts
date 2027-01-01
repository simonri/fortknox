/**
 * Oracle for agent.api.07 part 2: the company settings and dimension operations (what each says of itself, the title a staged
 * call gets, the legacy params it upgrades, what its input accepts and its answer holds). Recorded by record_agent_api07_part2.py.
 */
import type { ZodSafeParseResult } from "zod";

import * as companySettings from "@/lib/operations/company-settings";
import * as dimensionRetag from "@/lib/operations/dimension-retag";
import * as dimensionRules from "@/lib/operations/dimension-rules";
import * as dimensions from "@/lib/operations/dimensions";
import type { AnyOperation } from "@/lib/operations/types";
import { RetagLineDimensionsParamsSchema } from "@/lib/pending-operations/schemas/retag-line-dimensions";

const operations = [
  ...Object.values(companySettings),
  ...Object.values(dimensionRetag),
  ...Object.values(dimensionRules),
  ...Object.values(dimensions),
].filter(
  (value) => typeof value === "object" && "run" in value,
) as AnyOperation[];

const operation = (id: string): AnyOperation => {
  const found = operations.find((op) => op.id === id);
  if (!found) throw new Error(`no operation ${id}`);
  return found;
};

export const ids = () => operations.map((op) => op.id);

/** Everything but the functions and the schemas. */
export const shape = (id: string) =>
  JSON.parse(
    JSON.stringify(operation(id), (key, value) =>
      key === "input" || key === "output" ? undefined : value,
    ),
  );

export const title = (id: string, input: Record<string, unknown>) =>
  operation(id).mcp!.stage!.title(input);

export const upgraded = (id: string, params: Record<string, unknown>) =>
  operation(id).mcp!.stage!.upgradeParams!(params);

/** toSettingsResource: the public settings of a stored row. */
export const resource = (row: Record<string, unknown>) =>
  companySettings.toSettingsResource("c1", row);

interface Schema {
  description?: string;
  shape?: Record<string, Schema>;
  _zod: { def: { innerType?: Schema; element?: Schema } };
}

/** An object's fields by name: what each says of itself, and its own fields when it holds objects. */
const outline = (schema: Schema): Record<string, unknown> | null => {
  if (schema.shape)
    return Object.fromEntries(
      Object.entries(schema.shape).map(([name, field]) => [
        name,
        { description: descriptionOf(field), fields: outline(field) },
      ]),
    );
  const inner = schema._zod.def.innerType ?? schema._zod.def.element;
  return inner ? outline(inner) : null;
};
const descriptionOf = (field: Schema): string | null =>
  field.description ??
  (field._zod.def.innerType ? descriptionOf(field._zod.def.innerType) : null);

export const inputOutline = (id: string) =>
  outline(operation(id).input as unknown as Schema);
export const outputOutline = (id: string) =>
  outline(operation(id).output as unknown as Schema);

const answer = (parsed: ZodSafeParseResult<unknown>) =>
  parsed.success
    ? { data: parsed.data }
    : {
        issues: parsed.error.issues.map(({ code, path, message }) => ({
          code,
          path,
          message,
        })),
      };

export const parse = (id: string, input: unknown) =>
  answer(operation(id).input.safeParse(input));

/** What the approval of a staged retag accepts. */
export const parseStagedRetag = (params: unknown) =>
  answer(RetagLineDimensionsParamsSchema.safeParse(params));
