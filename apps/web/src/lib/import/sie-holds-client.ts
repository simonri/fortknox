/**
 * The announcement half of Accounted's src/lib/import/sie-holds-client.ts (import_export.api.20's row), copied as a
 * web lib by tenancy.delta.04 for the settings opening-balance review. The holds poll (fetchSIEHolds, the clock and
 * the intervals) comes with import_export's port of the file. The channel and event names are Accounted's, so a
 * future subscriber hears what this announces.
 */

const CHANGED_CHANNEL = "accounted-sie-holds";
const CHANGED_EVENT = "accounted:sie-holds-changed";

/**
 * Say that a hold or an opening-balance review may have changed: an import or
 * undo job was started or resumed, or a review was acknowledged. A
 * BroadcastChannel reaches every subscriber in this tab and the browser's
 * other tabs (the same post-then-close pattern as notifySessionExpired); a
 * window event stands in where BroadcastChannel is missing.
 */
export function announceSIEHoldsChanged(): void {
  if (typeof BroadcastChannel !== "undefined") {
    const channel = new BroadcastChannel(CHANGED_CHANNEL);
    channel.postMessage("changed");
    channel.close();
  } else if (typeof window !== "undefined") {
    window.dispatchEvent(new Event(CHANGED_EVENT));
  }
}

/** Subscribe to announceSIEHoldsChanged() from this tab and the browser's others. */
export function onSIEHoldsChanged(listener: () => void): () => void {
  if (typeof BroadcastChannel !== "undefined") {
    const channel = new BroadcastChannel(CHANGED_CHANNEL);
    channel.onmessage = () => listener();
    return () => channel.close();
  }
  if (typeof window === "undefined") return () => {};
  const handler = () => listener();
  window.addEventListener(CHANGED_EVENT, handler);
  return () => window.removeEventListener(CHANGED_EVENT, handler);
}
