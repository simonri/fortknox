/**
 * Oracle for closing.api.03 (part 2): what each request schema of the årsredovisning workflow answers a body with, and the
 * taxonomy entry points. Recorded by docs/port/tools/parity/record_closing_api03_workflow.py.
 */
import * as schemas from "@/lib/bokslut/arsredovisning/workflow-schemas";
import {
  getEntryPoint,
  resolveEntryPoint,
} from "@/lib/bokslut/ixbrl/taxonomy/entry-points";

export function workflowSchemas(name: string, body: unknown) {
  const schema = (schemas as Record<string, any>)[`${name}Schema`];
  const parsed = schema.safeParse(body);
  if (parsed.success) return { data: parsed.data };
  return {
    issues: parsed.error.issues.map((issue: any) => ({
      code: issue.code,
      path: issue.path,
      message: issue.message,
    })),
  };
}

export const entryPoints = (
  call: "get" | "resolve",
  given: string,
  k3Enabled: boolean,
) =>
  call === "get"
    ? getEntryPoint(given)
    : resolveEntryPoint(given as "k2" | "k3", { k3Enabled });
