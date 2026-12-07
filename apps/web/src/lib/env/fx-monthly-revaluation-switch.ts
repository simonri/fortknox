/**
 * Value stub of Accounted's src/lib/env/fx-monthly-revaluation-switch.ts (platform.api.10, row in
 * docs/port/manifest/stubs/tenancy.csv): whether the monthly currency revaluation (#523) is switched on in
 * this installation, read from NEXT_PUBLIC_FX_MONTHLY_REVALUATION_ENABLED. Off, as Accounted reads the
 * unset variable (flagEnabled(undefined) is false), until platform maps the
 * switch onto a FORTKNOX_* build variable.
 */
export function fxMonthlyRevaluationEnabled(): boolean {
  return false;
}
