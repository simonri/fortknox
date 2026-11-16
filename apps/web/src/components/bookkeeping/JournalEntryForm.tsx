"use client";

import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/bookkeeping/JournalEntryForm.tsx (bookkeeping.web.05), with the FormLine type and
 * the props EditKonteringDialog (integrations_core.web.03) passes. Rendering it throws until bookkeeping ports it.
 *
 * `submitUrl` is an API path without Accounted's `/api` prefix (EditKonteringDialog passes
 * `/extensions/ext/invoice-inbox/items/{id}/book-direct`): the port sends it through the API client, as every
 * ported `fetch('/api/...')` does (apps/web/src/lib/extensions/api-fetch.ts).
 */
export interface FormLine {
  account_number: string;
  debit_amount: string;
  credit_amount: string;
  line_description: string;
  currency?: string;
  amount_in_currency?: number;
  exchange_rate?: number;
  tax_code?: string | null;
  /** SIE dimension map {sie_dim_no: object_code}, e.g. {"1":"KS01","6":"P001"}. */
  dimensions?: Record<string, string>;
}

interface Props {
  onCreated?: () => void;
  onEntryCreated?: (entryId: string) => void;
  initialLines?: FormLine[];
  initialDate?: string;
  initialDescription?: string;
  initialNotes?: string;
  initialVoucherSeries?: string;
  /** JournalEntrySourceType (src/types) once bookkeeping lands. */
  sourceType?: string;
  sourceId?: string;
  submitUrl?: string;
  embedded?: boolean;
  bare?: boolean;
  editEntryId?: string;
  initialCurrency?: string;
  initialExchangeRate?: number;
  initialForeignAmount?: number;
  onUpdated?: () => void;
  extraBody?: Record<string, unknown>;
  duplicateMatchTransaction?: unknown;
  seriesPicker?: boolean;
  cashAccountId?: string | null;
  onDuplicateMatched?: (journalEntryId: string) => void;
}

export default function JournalEntryForm(_props: Props): never {
  throw new PortStub("src/components/bookkeeping/JournalEntryForm.tsx:default");
}
