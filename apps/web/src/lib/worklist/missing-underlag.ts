// MissingUnderlagSample of Accounted's src/lib/worklist/missing-underlag.ts (agent.api.13), with NextStepKind of
// lib/receipt-hunt/agent-worklist.ts, copied ahead for the Att göra row (reports.web.01). The agent module takes the
// file over.

export type NextStepKind =
  | "imported"
  | "not_mail"
  | "no_purchase"
  | "stripe"
  | "own_transfer"
  | "portal"
  | "kivra"
  | "paper"
  | "mail";

export interface MissingUnderlagSample {
  /** Total missing underlag, counted over the full set inside the RPC. */
  total: number;
  /** How many rows were actually classified: total, capped at the page size. */
  sampled: number;
  /** The most common errand among the sampled rows, largest amounts first. */
  top: { kind: NextStepKind; count: number } | null;
}
