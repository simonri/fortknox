/**
 * The browser part of Accounted's src/lib/invoices/peppol-access.ts (invoicing.api.08's row) that the settings Peppol
 * section reads, copied as a web lib by tenancy.delta.04 (EXECUTOR's web-copy rule). The server side, which reads
 * and writes the access rows, is invoicing's.
 */

/** Receiving is on once the identifier is published at the access point, or while it is being published. */
export function peppolReceivingOn(
  registrationStatus: string | null | undefined,
): boolean {
  return (
    registrationStatus === "registered" || registrationStatus === "pending"
  );
}
