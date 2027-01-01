/**
 * Oracle for agent.api.09 part 3: the salary run lifecycle and payment file operations (what each says of itself, the title of a staged
 * call, what its input accepts and its answer holds). Recorded by record_agent_api09_part3.py.
 */
import type { ZodSafeParseResult } from "zod";

import * as paymentFiles from "@/lib/operations/salary-payment-files";
import * as runLifecycle from "@/lib/operations/salary-run-lifecycle";
import type { AnyOperation } from "@/lib/operations/types";

const operations = [
  ...Object.values(runLifecycle),
  ...Object.values(paymentFiles),
] as AnyOperation[];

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

export const title = (
  id: string,
  input: Record<string, unknown>,
  preview?: Record<string, unknown>,
) => operation(id).mcp!.stage!.title(input, preview);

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
