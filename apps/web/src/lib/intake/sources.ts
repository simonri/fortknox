/**
 * Stub of INTAKE_SOURCE_IDS and IntakeSourceId from Accounted's src/lib/intake/sources.ts (documents.api.08), copied
 * for the web copy of arrival-display.ts (InboxArrivalProvenance, integrations_core.web.06). documents ports
 * sources.ts, exports the rest of it from here and drops this note.
 */

export const INTAKE_SOURCE_IDS = [
  "intake_email",
  "mailbox",
  "whatsapp",
  "upload",
  "peppol",
  "partner_api",
  "mcp",
  "migration",
  "system",
  "bank_feed",
  "bank_file",
  "sie",
  "billo",
  "kivra",
  "paypal",
  "portal",
] as const;

export type IntakeSourceId = (typeof INTAKE_SOURCE_IDS)[number];
