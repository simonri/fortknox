import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/inkorg/company-portals-client.ts (documents.web.02, part 2), with its types and
 * signatures, for InkorgPage (part 1): it never throws, as the original; every call answers a failure with no message
 * (the page's "could not save" toast) and marks itself. The part that ports the client replaces this file.
 */
export interface SavedPortal {
  id: string;
  vendor_name: string;
  url: string;
}

export type PortalAnswer<T> =
  | { ok: true; data: T }
  | { ok: false; message: string };

function stubbed<T>(name: string): Promise<PortalAnswer<T>> {
  markPortStub(`src/components/inkorg/company-portals-client.ts:${name}`);
  return Promise.resolve({ ok: false, message: "" });
}

export function addPortal(
  _transactionId: string,
  _url: string,
  _locale: "sv" | "en",
) {
  return stubbed<SavedPortal>("addPortal");
}

export function changePortal(_id: string, _url: string, _locale: "sv" | "en") {
  return stubbed<SavedPortal>("changePortal");
}

export function removePortal(_id: string, _locale: "sv" | "en") {
  return stubbed<{ id: string }>("removePortal");
}
