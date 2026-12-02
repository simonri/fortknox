"use client";

import {
  encodeStorageValue,
  markCompanySwitchInFlight,
  markSelfSwitchTarget,
  TAB_SYNC_CHANNEL,
  TAB_SYNC_STORAGE_KEY,
} from "@/lib/company/tab-guard";
import { apiFetch } from "@/lib/extensions/api-fetch";

/**
 * Accounted's switchCompany server action (src/lib/company/actions.ts) as the API's POST /company/switch
 * (api.companies.page_endpoints over create_company.switch_company): `{}` on success, else `{ error }` with the
 * action's codes ('Unauthorized', 'not_member', 'company_locked', 'persist_failed'). A response without a readable
 * code is `persist_failed`, the action's "retryable, never a permissions claim" answer; a network failure rejects, as
 * a failed server-action call did.
 */
async function switchCompany(companyId: string): Promise<{ error?: string }> {
  const res = await apiFetch("/company/switch", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ company_id: companyId }),
  });
  if (res.ok) return {};
  const body = (await res.json().catch(() => null)) as {
    error?: unknown;
  } | null;
  return {
    error: typeof body?.error === "string" ? body.error : "persist_failed",
  };
}

/**
 * Client-side company switch: persists the new active company via the
 * server action, notifies sibling tabs, then hard-reloads onto the new
 * company. Shared by CompanySwitcher (mobile sheet), the sidebar user-menu
 * flyout and the byrå cockpit so all use the exact same mechanism.
 *
 * `destination` (default '/') is where THIS tab lands after the switch: the
 * cockpit's soft switch (WL-09) enters a client directly on the target page
 * instead of bouncing via the start page. It is always a full-page load: the
 * hard navigation is what tears down React state, router cache, in-flight
 * fetches and blob URLs so nothing from the previous company survives.
 *
 * Returns an error code instead of navigating when the switch fails.
 */
export async function performCompanySwitch(
  companyId: string,
  options: { destination?: string } = {},
): Promise<{ error: string } | undefined> {
  // The tab guard blocks mutations from a mismatched tab, but the switch is
  // the sanctioned exception: it is both dialog exits and the deliberate
  // re-switch from a stale tab. Flag it around the call so the guard lets
  // exactly this request through.
  markCompanySwitchInFlight(true);
  let result: { error?: string };
  try {
    result = await switchCompany(companyId);
  } finally {
    markCompanySwitchInFlight(false);
  }
  if (result.error) {
    return { error: result.error };
  }
  // This tab's own switch: the broadcast below loops back into this tab's
  // CompanyTabSync (BroadcastChannel delivers to every same-name channel in
  // the same context except the posting object), and without this marker the
  // guard would raise its blocking dialog over the hard navigation already
  // in flight. The marker suppresses only the dialog; stray mutations from
  // this tab are still blocked until the reload lands.
  markSelfSwitchTarget(companyId);
  // Notify every other open tab of the same user so their tab guard can
  // react (blocking dialog, WL-09). BroadcastChannel is the live signal;
  // the localStorage write is the fallback (storage events fire in every
  // other same-origin tab even where BroadcastChannel is unavailable) and
  // the synchronous last-known value the mutation guard reads.
  try {
    window.localStorage.setItem(
      TAB_SYNC_STORAGE_KEY,
      encodeStorageValue(companyId),
    );
  } catch {
    // Storage may be unavailable (private mode); BroadcastChannel and the
    // focus-time server checks in CompanyTabSync still cover the other tabs.
  }
  if (typeof BroadcastChannel !== "undefined") {
    try {
      const channel = new BroadcastChannel(TAB_SYNC_CHANNEL);
      channel.postMessage({ companyId });
      channel.close();
    } catch {
      // Ignore: hard reload still happens below
    }
  }
  // Hard navigation: tears down React state, router cache, in-flight
  // fetches, blob URLs, etc. This is the whole point: nothing from the
  // previous company can survive the switch.
  window.location.assign(options.destination ?? "/");
  return undefined;
}

/**
 * The company_switcher message key for a switch that failed (the error code
 * performCompanySwitch returns): a lost membership and a company paused for
 * this account each say so; anything else is "could not be saved, try
 * again". For every entry point that enters a company (the byrå client list,
 * Nyckeltal), so a failed entry names its cause instead of a bare "could not
 * open". Ported early by tenancy.delta.01 for the byrå client list.
 */
export function companySwitchErrorKey(
  error: string,
): "error_no_access" | "error_locked" | "error_switch_failed" {
  if (error === "not_member") return "error_no_access";
  if (error === "company_locked") return "error_locked";
  return "error_switch_failed";
}
