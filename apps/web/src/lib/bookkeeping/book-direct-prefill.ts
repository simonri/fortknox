import { PortStub } from "@/lib/port-stub";
import type { InvoiceExtractionResult } from "@/types";

/**
 * Stub of Accounted's src/lib/bookkeeping/book-direct-prefill.ts (bookkeeping.api.02), the generated cost, VAT and
 * settlement rows of the Bokför direkt dialog (BookDirectlyDialog, integrations_core.web.03). The types are the TS's;
 * every function throws until bookkeeping ports the module (with lib/bookkeeping/vat-registration.ts, whose
 * VatRegistration is `boolean | null | undefined`).
 */
export type BookDirectLineRole = "cost" | "vat" | "settlement";

/** Form row for the book-direct dialog. Role and provenance never go to the API. */
export interface BookDirectFormLine {
  account_number: string;
  debit_amount: string;
  credit_amount: string;
  /** Kostnadsställe/projekt bag. A defined bag (possibly empty) means the picker row is open. */
  dimensions?: Record<string, string>;
  /** Present only on rows the prefill generator owns. */
  role?: BookDirectLineRole;
  /**
   * Account last written by the generator. Equal to `account_number` while
   * the leg still shows that default. Absent means the row is manual.
   */
  generated_account?: string;
  /**
   * Set when the user commits an account, including a commit of the same
   * number as the current default. Untouched settlement defaults follow the
   * resolved cash account; an explicit commit does not.
   */
  account_edited?: boolean;
}

export interface BookDirectPrefillOptions {
  vatRegistered?: boolean | null;
  suppressedRoles?: Iterable<BookDirectLineRole>;
}

export interface BookDirectPayloadLine {
  account_number: string;
  debit_amount: number;
  credit_amount: number;
  dimensions?: Record<string, string>;
}

const SOURCE = "src/lib/bookkeeping/book-direct-prefill.ts";

export function buildBookDirectPrefillLines(
  _extracted: InvoiceExtractionResult | null,
  _selectedTransactionAmount: number | null = null,
  _bankAccount = "1930",
  _options: BookDirectPrefillOptions = {},
): BookDirectFormLine[] {
  throw new PortStub(`${SOURCE}:buildBookDirectPrefillLines`);
}

export function reconcileBookDirectLines(
  _current: BookDirectFormLine[],
  _next: BookDirectFormLine[],
): BookDirectFormLine[] {
  throw new PortStub(`${SOURCE}:reconcileBookDirectLines`);
}

export function withExplicitAccountEdit(
  _line: BookDirectFormLine,
  _patch: Partial<
    Pick<
      BookDirectFormLine,
      "account_number" | "debit_amount" | "credit_amount"
    >
  >,
): BookDirectFormLine {
  throw new PortStub(`${SOURCE}:withExplicitAccountEdit`);
}

export function applyCostAccountSuggestion(
  _lines: BookDirectFormLine[],
  _account: string,
): BookDirectFormLine[] {
  throw new PortStub(`${SOURCE}:applyCostAccountSuggestion`);
}

export function manualBookDirectLines(
  _rows: ReadonlyArray<
    Pick<
      BookDirectFormLine,
      "account_number" | "debit_amount" | "credit_amount"
    >
  >,
): BookDirectFormLine[] {
  throw new PortStub(`${SOURCE}:manualBookDirectLines`);
}

export function toBookDirectPayloadLine(
  _line: BookDirectFormLine,
): BookDirectPayloadLine {
  throw new PortStub(`${SOURCE}:toBookDirectPayloadLine`);
}
