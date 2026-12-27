// Web copy of the vocabularies in Accounted's src/lib/bokslut/arsredovisning/workflow-schemas.ts: the revisor's opinions
// and the signer roles. The request schemas are the API's (annual_report/schemas.py).

/**
 * What the revisor's påteckning says about the revisionsberättelse, as the
 * profile stores it (annual_report_profiles.auditor_opinion). 'unmodified'
 * and 'modified' follow the taxonomy's split between a revisionsberättelse
 * without and with modifierade uttalanden; the others add the påteckningsmening
 * the revisor writes when the revisionsberättelse avstyrker, or neither
 * tillstyrker nor avstyrker, that the statements are adopted (the vallista
 * RevisorspateckningRevisionsberattelseAvstyrktResultatrakningenBalansrakningenList).
 * The mapping to taxonomy members lives in lib/bokslut/ixbrl/revisorspateckning.ts.
 */
export const AUDITOR_OPINIONS = [
  "unmodified",
  "modified",
  "avstyrkt_rr_br",
  "avstyrkt_rr",
  "avstyrkt_br",
  "avstyrkt_rr_varken_br",
  "avstyrkt_br_varken_rr",
  "varken_rr_br",
  "varken_rr",
  "varken_br",
] as const;
export type AuditorOpinion = (typeof AUDITOR_OPINIONS)[number];

/** The underskrifter roles ÅRL 2 kap. 7 § allows: the board and the VD. */
export const BOARD_SIGNER_ROLES = [
  "Styrelseledamot",
  "Styrelseordförande",
  "VD",
  "Verkställande direktör",
] as const;

/**
 * The revisor's roles in the roster. The revisor does not sign the
 * årsredovisning: ABL 9 kap. 28 § andra stycket has the revisor make a
 * hänvisning to the revisionsberättelse on it (the revisorspåteckning), and
 * 28 a § has every revisor do so when there are several. The role is the
 * title printed under the name and tagged as UnderskriftHandlingTitel;
 * "Huvudansvarig revisor" is the revisor a registered revisionsbolag
 * designates (ABL 9 kap. 19 §), tagged UnderskriftRevisorspateckningRevisorHuvudansvarig.
 */
export const AUDITOR_SIGNER_ROLES = [
  "Auktoriserad revisor",
  "Godkänd revisor",
  "Huvudansvarig revisor",
] as const;

/** Every roster role: the UI dropdown's set. */
export const SIGNER_ROLES = [
  ...BOARD_SIGNER_ROLES,
  ...AUDITOR_SIGNER_ROLES,
] as const;

/** Whether a roster role is one of the revisor's (case and spacing insensitive). */
export function isAuditorRole(role: string | null | undefined): boolean {
  if (!role) return false;
  const key = role.trim().replace(/\s+/g, " ").toLocaleLowerCase("sv");
  return AUDITOR_SIGNER_ROLES.some(
    (auditorRole) => auditorRole.toLocaleLowerCase("sv") === key,
  );
}
