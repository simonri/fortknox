// Stub of Accounted's src/lib/bokslut/arsredovisning/disposition-text.ts (closing.api.09) for the årsredovisning page
// (bookkeeping.delta.01): defaultDispositionText and isGeneratedDispositionText (re-exported there from
// src/lib/bolaget/meetings/disposition-sentence.ts) throw. Closing replaces it with its port. Row:
// docs/port/manifest/stubs/bookkeeping.csv.

import { PortStub } from "@/lib/port-stub";

export interface DispositionTextAmounts {
  proposed_dividend: number;
  /** The sum at the meeting's disposal: fritt eget kapital. */
  total: number;
}

export function defaultDispositionText(
  _amounts: DispositionTextAmounts,
): string {
  throw new PortStub(
    "src/lib/bokslut/arsredovisning/disposition-text.ts:defaultDispositionText",
  );
}

export function isGeneratedDispositionText(_text: string): boolean {
  throw new PortStub(
    "src/lib/bolaget/meetings/disposition-sentence.ts:isGeneratedDispositionText",
  );
}
