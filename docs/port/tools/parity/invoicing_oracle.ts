/**
 * Oracle for invoicing.api.01's inline TS with no Accounted export: POST /api/invoices/[id]/refresh-exchange-rate's
 * SEK twin (src/app/api/invoices/[id]/refresh-exchange-rate/route.ts), copied as it is there, over the amounts
 * PostgREST handed it (numeric columns as JSON numbers, so doubles) and the Riksbanken rate (a double). Recorded by
 * record_invoicing.py into invoicing/refresh_fx_to_sek.expected.json.gz; the Python port is the route's `to_sek`
 * (round_ore(to_double(amount) * rate)).
 */

import { roundOre } from "@/lib/money";

export function refreshFxToSek(amount: number, rate: number): number {
  const toSek = (amount: number) => roundOre(amount * rate);
  return toSek(amount);
}
