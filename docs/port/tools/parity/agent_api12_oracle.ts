/**
 * Oracle for the operation ported early by agent.api.12, inbox-items.set-purchase-category: what it says of itself, the title and pinned
 * params of a staged call, and what its input accepts. Recorded by record_agent_api12.py.
 */
import { inboxItemsSetPurchaseCategory as operation } from "@/lib/operations/inbox-purchase-category";

/** Everything but the functions and the schemas. */
export const shape = () =>
  JSON.parse(
    JSON.stringify(operation, (key, value) =>
      key === "input" || key === "output" ? undefined : value,
    ),
  );

interface Field {
  description?: string;
  _zod: { def: { innerType?: Field } };
}
const descriptionOf = (field: Field): string | null =>
  field.description ??
  (field._zod.def.innerType ? descriptionOf(field._zod.def.innerType) : null);

export const inputFields = () =>
  Object.fromEntries(
    Object.entries(
      (operation.input as unknown as { shape: Record<string, Field> }).shape,
    ).map(([name, field]) => [name, descriptionOf(field)]),
  );

export const staged = (
  input: Record<string, unknown>,
  preview: Record<string, unknown>,
) => ({
  title: operation.mcp!.stage!.title(input as never, preview),
  params: operation.mcp!.stage!.pinParams!(input as never, preview),
});

export const parse = (input: unknown) => {
  const parsed = operation.input.safeParse(input);
  return parsed.success
    ? { data: parsed.data }
    : {
        issues: parsed.error.issues.map(({ code, path, message }) => ({
          code,
          path,
          message,
        })),
      };
};
