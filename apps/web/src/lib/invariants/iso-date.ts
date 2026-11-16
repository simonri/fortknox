/**
 * ISO calendar date format (`YYYY-MM-DD`): ISO_DATE_RE of Accounted's src/lib/invariants/iso-date.ts (platform,
 * services/api api.common.invariants), copied for RegisterExpenseDialog (integrations_core.web.04).
 *
 * Accounting dates are exchanged and stored as `YYYY-MM-DD`, never as a locale format and never as a timestamp.
 */

/** `YYYY-MM-DD` shape. Does not check that the date exists. */
export const ISO_DATE_RE = /^\d{4}-\d{2}-\d{2}$/;
