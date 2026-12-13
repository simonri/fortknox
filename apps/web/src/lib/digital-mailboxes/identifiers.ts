// Web stub (PLAN 4.10, RULINGS 1) of Accounted's src/lib/digital-mailboxes/identifiers.ts (channels,
// channels.api.06): phoneToE164, verbatim, for the Billo form of the Inkorg's Lägg till brevlåda
// (documents.web.01), pinned by identifiers.test.ts. The owner's port replaces it.

/** A Swedish mobile number as E.164 (+46...), or null when it is not one Billo accepts. */
export function phoneToE164(raw: string | null | undefined): string | null {
  if (!raw) return null;
  const trimmed = raw.trim();
  let digits = trimmed.replace(/\D/g, "");
  if (!digits) return null;
  if (trimmed.startsWith("+")) digits = `+${digits}`;
  else if (digits.startsWith("00")) digits = `+${digits.slice(2)}`;
  else if (digits.startsWith("0")) digits = `+46${digits.slice(1)}`;
  else if (digits.startsWith("46")) digits = `+${digits}`;
  else return null;
  return /^\+[1-9]\d{7,14}$/.test(digits) ? digits : null;
}
