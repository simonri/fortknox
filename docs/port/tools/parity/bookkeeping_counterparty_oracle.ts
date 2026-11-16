/**
 * Oracle for bookkeeping.api.04: the pure parts of lib/bookkeeping/category-mapping.ts and
 * lib/bookkeeping/counterparty-templates.ts (the category and counterparty-template MappingResult builders, which
 * produce the VAT lines a bank booking posts). A throw is returned as {error: message}, so the recording pins the
 * message an agent or user reads, not only that it threw. Recorded by
 * docs/port/tools/parity/record_bookkeeping_counterparty.py.
 */

import { buildMappingResultFromCategory } from "@/lib/bookkeeping/category-mapping";
import {
  buildMappingResultFromCounterpartyTemplate,
  type CounterpartyTemplateMatch,
} from "@/lib/bookkeeping/counterparty-templates";
import type {
  CategorizationTemplate,
  EntityType,
  MappingResult,
  Transaction,
  TransactionCategory,
  VatTreatment,
} from "@/types";

type Outcome = MappingResult | { error: string };

function guarded(fn: () => MappingResult): Outcome {
  try {
    return fn();
  } catch (err) {
    return { error: err instanceof Error ? err.message : String(err) };
  }
}

export function categoryMapping(
  category: TransactionCategory,
  transaction: Transaction,
  isBusiness: boolean,
  entityType: EntityType,
  vatTreatment?: VatTreatment,
  vatAmountOverride?: number | null,
  vatRegistered?: boolean | null,
  reverseChargeKind?: string | null,
): Outcome {
  return guarded(() =>
    buildMappingResultFromCategory(
      category,
      transaction,
      isBusiness,
      entityType,
      vatTreatment,
      vatAmountOverride,
      vatRegistered,
      reverseChargeKind as never,
    ),
  );
}

export function counterpartyMapping(
  template: CategorizationTemplate,
  matchMethod: CounterpartyTemplateMatch["matchMethod"],
  confidence: number,
  transaction: Transaction,
  entityType: EntityType,
  vatRegistered?: boolean | null,
): Outcome {
  return guarded(() =>
    buildMappingResultFromCounterpartyTemplate(
      { template, matchMethod, confidence },
      transaction,
      entityType,
      vatRegistered,
    ),
  );
}
