// Port of Accounted's src/components/inkorg/company-portals-client.ts (documents.web.02). Fortknox: fetch('/api/...')
// is apiFetch on the API's path (Accounted's without /api); a network failure rejects as fetch did.

import { notifySessionExpired } from "@/lib/auth/session-timeout-shared";
import { getResponseErrorMessage } from "@/lib/errors/get-error-message";
import { type ApiFetchInit, apiFetch } from "@/lib/extensions/api-fetch";

/** A company portal as /api/inkorg/portals answers it, as far as the page reads it. */
export interface SavedPortal {
  id: string;
  vendor_name: string;
  url: string;
}

export type PortalAnswer<T> =
  | { ok: true; data: T }
  | { ok: false; message: string };

/** One call to /api/inkorg/portals. Never throws: a failure is an answer the page tells the person about. */
async function call<T>(
  path: string,
  init: ApiFetchInit,
  locale: "sv" | "en",
): Promise<PortalAnswer<T>> {
  try {
    const res = await apiFetch(path, {
      ...init,
      headers: { "content-type": "application/json" },
    });
    if (!res.ok) {
      notifySessionExpired(res);
      return {
        ok: false,
        message: await getResponseErrorMessage(res, undefined, locale),
      };
    }
    const json = (await res.json()) as { data?: T };
    return json.data
      ? { ok: true, data: json.data }
      : { ok: false, message: "" };
  } catch {
    return { ok: false, message: "" };
  }
}

/** "The invoice is in a portal": the server reads the supplier off the purchase. */
export function addPortal(
  transactionId: string,
  url: string,
  locale: "sv" | "en",
) {
  return call<SavedPortal>(
    "/inkorg/portals",
    {
      method: "POST",
      body: JSON.stringify({ transaction_id: transactionId, url }),
    },
    locale,
  );
}

export function changePortal(id: string, url: string, locale: "sv" | "en") {
  return call<SavedPortal>(
    `/inkorg/portals/${id}`,
    { method: "PATCH", body: JSON.stringify({ url }) },
    locale,
  );
}

export function removePortal(id: string, locale: "sv" | "en") {
  return call<{ id: string }>(
    `/inkorg/portals/${id}`,
    { method: "DELETE" },
    locale,
  );
}
