// Web copy of the part of Accounted's src/lib/salary/employee-update-rules.ts the employee edit form reads (verbatim;
// the whole module lives in api.salary.employee_update_rules).
/**
 * The update key that carries the kollektivavtal confirmation. A request key
 * only, never an employees column: the confirmation is recorded in audit_log.
 */
export const SAMMALONEREGELN_KOLLEKTIVAVTAL_KEY =
  "sammaloneregeln_kollektivavtal_confirmed";

/**
 * The employment degree change a sammalöneregeln employee would keep after
 * this update, or null: null when the degree is not sent, is sent unchanged
 * (the dashboard form always sends it), or the row will not be on
 * sammalöneregeln after the update.
 */
export function sammaloneregelnDegreeChange(
  existing: Record<string, unknown>,
  patch: Record<string, unknown>,
): { from: number; to: number } | null {
  const sent = patch.employment_degree;
  if (sent === undefined || sent === null) return null;
  const from = Number(existing.employment_degree ?? 100);
  const to = Number(sent);
  if (from === to) return null;
  const rule =
    patch.vacation_rule !== undefined
      ? patch.vacation_rule
      : existing.vacation_rule;
  return rule === "sammaloneregeln" ? { from, to } : null;
}
