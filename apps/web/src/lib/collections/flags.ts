/**
 * Accounted's src/lib/collections/flags.ts, in part: the start state the web code reads (invoicing.delta.01). The gate
 * itself runs in the API.
 */
export type CollectionsStartState = "hidden" | "upgrade" | "activate" | "ready";
