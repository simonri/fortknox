/**
 * Value stub of Accounted's src/lib/env/contract-revenue-switch.ts (platform.api.10, row in
 * docs/port/manifest/stubs/tenancy.csv): whether pågående arbeten (K3 kapitel 23) is switched on in
 * this installation, read from NEXT_PUBLIC_CONTRACT_REVENUE_ENABLED. Off, as Accounted reads the
 * unset variable (flagEnabled(undefined) is false), until platform maps the
 * switch onto a FORTKNOX_* build variable.
 */
export function contractRevenueEnabled(): boolean {
  return false;
}
