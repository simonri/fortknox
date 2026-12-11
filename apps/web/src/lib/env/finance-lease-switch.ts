/**
 * Port of Accounted's src/lib/env/finance-lease-switch.ts. FORTKNOX_FINANCE_LEASE_ENABLED (Accounted's
 * NEXT_PUBLIC_FINANCE_LEASE_ENABLED): the register of finansiella leasingavtal under K3 kapitel 20 (the page under
 * bokslut, its routes and the company's opt-in). Unset = off until the operator flips it. With the switch on, a
 * company still keeps the 20.29 relief until it chooses capitalisation. On only for exactly "true" (flagEnabled).
 */
export function financeLeaseEnabled(): boolean {
  return import.meta.env.FORTKNOX_FINANCE_LEASE_ENABLED === "true";
}
