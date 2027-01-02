// The web half of Accounted's src/lib/worklist/missing-underlag.ts: what the Att göra row draws, with NextStepKind of
// lib/receipt-hunt/agent-worklist.ts. The API makes the sample (api.agent.worklist.missing_underlag).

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
