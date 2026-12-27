// The part of Accounted's src/lib/reports/income-definitions.ts a page shows; the server's port, with the account
// ranges and definitions, is services/api/src/api/reports/income_definitions.py.

/**
 * The name of net_result wherever the income statement shows it: the page,
 * the PDF and the xlsx. The figure leaves out every bokslut entry (see
 * basis), so it is not the årsredovisning's "Årets resultat", which comes
 * after bokslutsdispositioner and skatt.
 */
export const NET_RESULT_LABEL = "Resultat före bokslutstransaktioner";
