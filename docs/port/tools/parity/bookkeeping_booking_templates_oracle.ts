/**
 * Oracle for bookkeeping.api.03: lib/bookkeeping/booking-templates.ts, the static template catalogue and the pure
 * template matcher/mapper the mapping engine runs (PLAN §6.2 "the mapping engine"). Results are reduced to template
 * ids where the TS returns template objects, since the catalogue itself is pinned once by `templates`.
 * Recorded by docs/port/tools/parity/record_bookkeeping_booking_templates.py.
 */

import {
  BOOKING_TEMPLATES,
  type BookingTemplate,
  buildMappingResultFromTemplate,
  findMatchingTemplates,
  getAdvancedTemplates,
  getCommonTemplates,
  getTemplateById,
  getTemplateGroups,
  getTemplatesByGroup,
  getTemplatesByMcc,
  searchTemplates,
  type TemplateGroup,
  validateTemplateForEntity,
} from "@/lib/bookkeeping/booking-templates";
import type { EntityType, Transaction } from "@/types";

const ids = (templates: readonly BookingTemplate[]): string[] =>
  templates.map((t) => t.id);

/** The whole catalogue, in order, every key as declared. */
export function templates(): readonly BookingTemplate[] {
  return BOOKING_TEMPLATES;
}

/** getTemplateGroups(), with each group's templates as ids. */
export function groups(): unknown[] {
  return getTemplateGroups().map((g) => ({
    ...g,
    templates: ids(g.templates),
  }));
}

export function byGroup(group: TemplateGroup): string[] {
  return ids(getTemplatesByGroup(group));
}

export function byMcc(mcc: number): string[] {
  return ids(getTemplatesByMcc(mcc));
}

export function byId(id: string): string | null {
  return getTemplateById(id)?.id ?? null;
}

export function search(query: string, entityType?: EntityType): string[] {
  return ids(searchTemplates(query, entityType));
}

export function common(
  entityType?: EntityType,
  direction?: "expense" | "income" | "transfer",
): string[] {
  return ids(getCommonTemplates(entityType, direction));
}

export function advanced(
  entityType?: EntityType,
  direction?: "expense" | "income" | "transfer",
): string[] {
  return ids(getAdvancedTemplates(entityType, direction));
}

export function validate(id: string, entityType: EntityType): unknown {
  return validateTemplateForEntity(getTemplateById(id)!, entityType);
}

/** findMatchingTemplates over a partial transaction: [{id, confidence}] in result order. */
export function match(
  transaction: Partial<Transaction>,
  entityType?: EntityType,
): unknown[] {
  return findMatchingTemplates(transaction as Transaction, entityType).map(
    (m) => ({
      id: m.template.id,
      confidence: m.confidence,
    }),
  );
}

/** buildMappingResultFromTemplate for a catalogue template with `overrides` spread over it. */
export function mapping(
  id: string,
  overrides: Partial<BookingTemplate>,
  transaction: Partial<Transaction>,
  entityType: EntityType,
  vatRegistered?: boolean | null,
): unknown {
  const template = { ...getTemplateById(id)!, ...overrides };
  return buildMappingResultFromTemplate(
    template,
    transaction as Transaction,
    entityType,
    vatRegistered,
  );
}
