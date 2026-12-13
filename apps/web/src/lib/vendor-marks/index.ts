/**
 * Stub of Accounted's src/lib/vendor-marks (parties.api.05) for the web copy of lib/inkorg/names.ts
 * (documents.api.06). Non-throwing (markPortStub): readableName sets every row title of the Inkorg list, so a thrown
 * PortStub would blank the page. Until parties ports the marks, no known vendor's own spelling is taught to title
 * case ("IKEA" reads "Ikea"), and no bank text is recognised as a known vendor (vendorKeyFor answers null, for the web
 * copy of lib/inkorg/missing.ts, documents.api.07); parties replaces this file with the port.
 */
import { markPortStub } from "@/lib/port-stub";

export type VendorKey = string;

export type VendorLook = { title: string };

export const VENDOR_KEYS: readonly VendorKey[] = [];
markPortStub("src/lib/vendor-marks/match.ts:VENDOR_KEYS");

export function vendorLook(_key: VendorKey): VendorLook | null {
  markPortStub("src/lib/vendor-marks/index.ts:vendorLook");
  return null;
}

export function vendorKeyFor(
  _text: string | null | undefined,
): VendorKey | null {
  markPortStub("src/lib/vendor-marks/match.ts:vendorKeyFor");
  return null;
}
