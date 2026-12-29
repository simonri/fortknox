/**
 * The browser half of Accounted's src/lib/import/sie-legacy-recovery.ts: the recovery route's answer and where it
 * sends the user. The assessment itself is api.sie.legacy_recovery.
 */
export type SIELegacyPeriodResolution =
  | "linked"
  | "exact_dates"
  | "missing"
  | "ambiguous"
  | "conflicting";

interface RecoveryPeriod {
  id: string;
  period_start: string;
  period_end: string;
  is_closed: boolean;
  locked_at: string | null;
  import_hold: string | null;
}

export interface SIELegacyRecoveryAssessment {
  importId: string;
  status: string;
  /** A stored pointer is not proof that the original file is readable or unchanged. */
  hasArchiveReference: boolean;
  periodResolution: SIELegacyPeriodResolution;
  period: RecoveryPeriod | null;
  companyLock: { known: boolean; through: string | null };
  /** Period-wide observations, never ownership or reset/undo eligibility. Includes drafts. */
  entries: { all: number; posted: number; importOrOpening: number } | null;
  assessedAt: string;
}

/**
 * Where a legacy import's review sends the user next (#2566).
 *
 * A legacy import can be neither undone nor replaced: its verifikat carry no
 * batch identity, so nothing may infer which ones it wrote. What an owner or
 * administrator can do alone is reset the whole open year (Nollställ) and
 * import again. This only decides whether that page is worth pointing at; it
 * grants nothing. Every guard stays in reset_fiscal_year, which still refuses
 * for reasons this overview cannot see (filed VAT, durable import history).
 */
export function legacySIENextStep(
  assessment: Pick<SIELegacyRecoveryAssessment, "period" | "companyLock">,
): "reset_year" | "support" {
  const { period, companyLock } = assessment;
  if (!period || period.is_closed || period.locked_at || period.import_hold)
    return "support";
  // ISO dates compare as strings. An unknown lock state is not an open year.
  if (
    !companyLock.known ||
    (companyLock.through && companyLock.through >= period.period_start)
  )
    return "support";
  return "reset_year";
}
