/**
 * Oracle for agent.api.11 part 2: the VAT filing record and momsredovisning operations (what each says of itself, the title, pinned
 * params and extras of a staged call, what its input accepts and its answer holds), and a staged create_invoice: what its params
 * accept and the words of a builder refusal. Recorded by record_agent_api11_part2.py.
 */
import type { ZodSafeParseResult } from "zod";

import type { AnyOperation } from "@/lib/operations/types";
import * as filings from "@/lib/operations/vat-filings";
import * as settlement from "@/lib/operations/vat-settlement";
import {
  CreateInvoiceParamsSchema,
  describeInvoiceBuildRefusal,
} from "@/lib/pending-operations/build-staged-invoice";

const operations = Object.values({ ...filings, ...settlement }).filter(
  (value) => typeof value === "object" && "run" in value,
) as unknown as AnyOperation[];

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

/** What the approver sees of a staged call, the params it stages and what the staging answer adds, where the operation says so. */
export const staged = (
  id: string,
  input: Record<string, unknown>,
  preview: Record<string, unknown>,
) => {
  const stage = operation(id).mcp!.stage!;
  return JSON.parse(
    JSON.stringify({
      preview: stage.preview ? stage.preview(input, preview) : null,
      params: stage.pinParams ? stage.pinParams(input, preview) : null,
      extras: stage.extras ? stage.extras(input, preview) : null,
    }),
  );
};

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

export const invoiceParams = (params: unknown) =>
  answer(CreateInvoiceParamsSchema.safeParse(params));

export const refusalText = (code: string, details?: Record<string, unknown>) =>
  describeInvoiceBuildRefusal(code, details);
