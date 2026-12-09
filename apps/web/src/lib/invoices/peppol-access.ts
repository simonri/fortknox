/**
 * The browser part of Accounted's src/lib/invoices/peppol-access.ts (invoicing.api.08's row) that the settings Peppol
 * section reads, copied as a web lib by tenancy.delta.04 (EXECUTOR's web-copy rule); peppolConnectionState added by
 * tenancy.delta.06 for the Kopplingar section. The server side, which reads and writes the access rows, is invoicing's.
 */

/** Receiving is on once the identifier is published at the access point, or while it is being published. */
export function peppolReceivingOn(
  registrationStatus: string | null | undefined,
): boolean {
  return (
    registrationStatus === "registered" || registrationStatus === "pending"
  );
}

/**
 * The company's Peppol connection in one word, read by the Peppol page and the
 * Kopplingar row alike: receiving (identifier published), sending (access
 * granted, nothing published) or off. The row once read only the
 * registration, so send-only access showed Inte kopplad.
 */
export function peppolConnectionState(
  access: { send_enabled: boolean } | null | undefined,
  registrationStatus: string | null | undefined,
): "receiving" | "sending" | "off" {
  if (peppolReceivingOn(registrationStatus)) return "receiving";
  return access?.send_enabled ? "sending" : "off";
}
