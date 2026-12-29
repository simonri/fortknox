/**
 * Oracle for corporate.api.02 (part 3): what the terms of each kind of decision parse to, or the issues that refuse them.
 * Recorded by docs/port/tools/parity/record_corporate_api02_payloads.py.
 */

import {
  AUDITOR_ELECTION_ROLES,
  BOARD_ELECTION_ROLES,
  DECISION_PAYLOAD_SCHEMAS,
  parseDecisionPayload,
} from "@/lib/bolaget/meetings/payloads";

export const payload = (kind: any, body: unknown) =>
  parseDecisionPayload(kind, body);

/** Each kind's fields in their order, and the roles an election fills. */
export const vocabulary = () => ({
  fields: Object.entries(DECISION_PAYLOAD_SCHEMAS).map(([kind, schema]) => [
    kind,
    Object.keys(schema.shape),
  ]),
  board: BOARD_ELECTION_ROLES,
  auditor: AUDITOR_ELECTION_ROLES,
});
