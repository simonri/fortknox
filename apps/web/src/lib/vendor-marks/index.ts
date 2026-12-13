/**
 * Stub of Accounted's src/lib/vendor-marks (parties.api.05) for the web copy of lib/inkorg/names.ts
 * (documents.api.06). Non-throwing (markPortStub): readableName sets every row title of the Inkorg list, so a thrown
 * PortStub would blank the page. Until parties ports the marks, no known vendor's own spelling is taught to title
 * case ("IKEA" reads "Ikea"); parties replaces this file with the port.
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
