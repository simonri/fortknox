/**
 * Oracle for purchasing.api.07: the attest settings' two request bodies, AttestPolicyInput and AttestSubstituteInput
 * (lib/operations/supplier-invoice-attest.ts, agent.api.23's file), as a door reads them: the parsed value, or the
 * issues' paths and messages. Recorded by docs/port/tools/parity/record_purchasing_api07.py.
 */

import {
  AttestPolicyInput,
  AttestSubstituteInput,
} from "@/lib/operations/supplier-invoice-attest";

const SCHEMAS = {
  policy: AttestPolicyInput,
  substitute: AttestSubstituteInput,
};

export function parseAttestBody(
  schema: keyof typeof SCHEMAS,
  body: unknown,
): unknown {
  const parsed = SCHEMAS[schema].safeParse(body);
  if (parsed.success) return { data: parsed.data };
  return {
    issues: parsed.error.issues.map((issue) => [
      issue.path.join("."),
      issue.message,
    ]),
  };
}
