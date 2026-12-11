/**
 * Value stub of Accounted's src/lib/env/finance-lease-switch.ts (platform.api.10, row in
 * docs/port/manifest/stubs/tenancy.csv): whether the lessee's finance lease register (K3 kapitel 20) is switched on in
 * this installation, read from NEXT_PUBLIC_FINANCE_LEASE_ENABLED. Off, as Accounted reads the
 * unset variable (flagEnabled(undefined) is false), until platform maps the
 * switch onto a FORTKNOX_* build variable.
 */
export function financeLeaseEnabled(): boolean {
  return false;
}
