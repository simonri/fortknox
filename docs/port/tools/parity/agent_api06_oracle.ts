/**
 * Oracle for agent.api.06: the kontoplan operations (what each says of itself, the title a staged call gets, what its input
 * accepts) and the accounting tasks. Recorded by record_agent_api06.py.
 */
import * as tasks from "@/lib/ai-handoff/tasks";
import * as accounts from "@/lib/operations/accounts";
import type { AnyOperation } from "@/lib/operations/types";

const operations = Object.values(accounts) as AnyOperation[];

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

const fieldDescriptions = (id: string) => {
  const { shape: fields } = operation(id).input as unknown as {
    shape: Record<string, { description?: string }>;
  };
  return Object.fromEntries(
    Object.entries(fields).map(([name, field]) => [
      name,
      field.description ?? null,
    ]),
  );
};
export const inputFields = (id: string) => fieldDescriptions(id);

export const parse = (id: string, input: unknown) => {
  const parsed = operation(id).input.safeParse(input);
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

export const accountingTasks = () => ({
  tasks: tasks.ACCOUNTING_TASKS,
  instructions: tasks.ACCOUNTING_TASK_INSTRUCTIONS,
  max: tasks.MAX_HANDOFF_RECORDS,
});
