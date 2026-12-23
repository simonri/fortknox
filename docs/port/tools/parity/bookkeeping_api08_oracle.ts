/**
 * Oracle for bookkeeping.api.08: the supplier-invoice registration and credit-note verifikat
 * (lib/bookkeeping/supplier-invoice-entries.ts buildSupplierInvoiceRegistrationEntryInput, createSupplierCreditNoteEntry)
 * and the pure builders beside them (buildSupplierInvoicePrivatelyPaidLines, largestExpenseAccount), the pure helpers
 * of transaction-entries.ts (buildTransactionEntryLines, transactionBusinessEvent), supplier-payment-amounts.ts (resolveSupplierPaymentSek,
 * supplierPaymentSekInputIssue), vat-amount-override.ts (applyVatAmountOverride), template-library.ts (applyTemplate,
 * deriveTemplateLinesFromBooking, convertLibraryToBookingTemplate, getTemplateScope), template-groups.ts
 * (groupForAccount, libraryTemplateGroup, deriveLibraryCategory) and template-source-type.ts.
 *
 * The two entry generators' only side effects are the engine calls, so `./engine` is swapped for
 * bookkeeping_rot_rut_engine_stand_in.ts (a module.registerHooks resolve hook, installed before
 * supplier-invoice-entries.ts loads), as the Accounted tests vi.mock it: findFiscalPeriod answers the case's
 * `fiscalPeriodId` and records the date asked for, createJournalEntry returns the input it was given (through the posting
 * port, POSTING_EVENTS off), and fetchChartVatTreatments answers the case's momskoder. resolveSupplierPaymentSek's one
 * read, the document_carried_sek RPC, answers the case's `carried`. Each call returns
 * {periodDate, input}, or the throw. Inputs are passed as they are, `null` option fields dropped where the TS
 * distinguishes undefined. Recorded by docs/port/tools/parity/record_bookkeeping_api08.py.
 */

import { registerHooks } from "node:module";
import { resolve } from "node:path";
import { pathToFileURL } from "node:url";
import {
  resolveSupplierPaymentSek,
  supplierPaymentSekInputIssue,
} from "@/lib/bookkeeping/supplier-payment-amounts";
import {
  deriveLibraryCategory,
  groupForAccount,
  libraryTemplateGroup,
} from "@/lib/bookkeeping/template-groups";
import {
  applyTemplate,
  convertLibraryToBookingTemplate,
  deriveTemplateLinesFromBooking,
  getTemplateScope,
} from "@/lib/bookkeeping/template-library";
import { sourceTypeForTemplateCategory } from "@/lib/bookkeeping/template-source-type";
import { applyVatAmountOverride } from "@/lib/bookkeeping/vat-amount-override";
import type { ChartVatCode } from "@/lib/bookkeeping/vat-entries";

type Momskoder = Record<string, ChartVatCode>;
type Capture = {
  fiscalPeriodId: string | null;
  periodDate: string | null;
  momskoder?: Map<string, ChartVatCode>;
};
const state: Capture = { fiscalPeriodId: null, periodDate: null };
(globalThis as Record<string, unknown>).__rotRutOracle = state;

const ENGINE_STAND_IN = pathToFileURL(
  resolve(__dirname, "bookkeeping_rot_rut_engine_stand_in.ts"),
).href;

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (
      /(^\.|\/bookkeeping)\/(engine|chart-vat-treatments)$/.test(specifier) &&
      /\/lib\/(bookkeeping\/(supplier-invoice-entries|transaction-entries)|posting\/(port|ledger-adapter))\.ts$/.test(
        context.parentURL ?? "",
      )
    ) {
      return { url: ENGINE_STAND_IN, shortCircuit: true };
    }
    return nextResolve(specifier, context);
  },
});

// Loaded on first use, after the hook is in place (tsx compiles this file as CommonJS: no top-level await).
let supplier: Promise<
  typeof import("@/lib/bookkeeping/supplier-invoice-entries")
> | null = null;
function supplierEntries() {
  supplier ??= import("@/lib/bookkeeping/supplier-invoice-entries");
  return supplier;
}
let transaction: Promise<
  typeof import("@/lib/bookkeeping/transaction-entries")
> | null = null;
function transactionEntries() {
  transaction ??= import("@/lib/bookkeeping/transaction-entries");
  return transaction;
}

function dropNulls<T extends object>(input: T): T {
  return Object.fromEntries(
    Object.entries(input).filter(([, v]) => v !== null),
  ) as T;
}

async function withEngine(
  fiscalPeriodId: string | null,
  momskoder: Momskoder,
  call: () => Promise<unknown>,
): Promise<unknown> {
  state.momskoder = new Map(Object.entries(momskoder));
  state.fiscalPeriodId = fiscalPeriodId;
  state.periodDate = null;
  const input = await call();
  return { periodDate: state.periodDate, input };
}

export async function registration(
  fiscalPeriodId: string | null,
  invoice: never,
  items: never,
  supplierType: string,
  supplierName: string | null,
  momskoder: Momskoder,
): Promise<unknown> {
  const m = await supplierEntries();
  return withEngine(fiscalPeriodId, momskoder, () =>
    m.buildSupplierInvoiceRegistrationEntryInput(
      {} as never,
      "company-1",
      invoice,
      items,
      supplierType,
      supplierName ?? undefined,
    ),
  );
}

export async function creditNote(
  fiscalPeriodId: string | null,
  creditNote: never,
  items: never,
  supplierType: string,
  supplierName: string | null,
  momskoder: Momskoder,
  invoicePayableSek: number | null,
): Promise<unknown> {
  const m = await supplierEntries();
  return withEngine(fiscalPeriodId, momskoder, () =>
    m.createSupplierCreditNoteEntry(
      {} as never,
      "company-1",
      "user-1",
      creditNote,
      items,
      supplierType,
      supplierName ?? undefined,
      invoicePayableSek,
    ),
  );
}

export async function privatelyPaid(
  invoice: never,
  items: never,
  liabilityAccount: string,
  description: string,
  supplierType: string | null,
  momskoder: Momskoder,
): Promise<unknown> {
  const m = await supplierEntries();
  return m.buildSupplierInvoicePrivatelyPaidLines(
    invoice,
    items,
    liabilityAccount,
    description,
    { supplierType, chartVatTreatments: new Map(Object.entries(momskoder)) },
  );
}

export async function largestExpense(items: never): Promise<unknown> {
  const m = await supplierEntries();
  return m.largestExpenseAccount(items);
}

export async function transactionLines(
  transaction: never,
  mapping: never,
): Promise<unknown> {
  return (await transactionEntries()).buildTransactionEntryLines(
    transaction,
    mapping,
  );
}

export async function transactionEvent(
  transaction: never,
  mapping: never,
  context: never,
  rubricVersion: string,
): Promise<unknown> {
  return (await transactionEntries()).transactionBusinessEvent(
    transaction,
    mapping,
    context,
    rubricVersion,
  );
}

export function paymentSek(
  invoice: never,
  input: Parameters<typeof resolveSupplierPaymentSek>[3],
  carried: unknown,
): Promise<unknown> {
  const supabase = { rpc: async () => ({ data: carried, error: null }) };
  return resolveSupplierPaymentSek(
    supabase as never,
    "company-1",
    invoice,
    dropNulls(input),
  );
}

export function inputIssue(
  opts: Parameters<typeof supplierPaymentSekInputIssue>[0],
): unknown {
  return supplierPaymentSekInputIssue(dropNulls(opts));
}

export function vatOverride(
  result: never,
  transaction: never,
  treatment: never,
  vatAmount: number,
): unknown {
  return applyVatAmountOverride(result, transaction, treatment, vatAmount);
}

export function template(lines: never, total: number): unknown {
  return applyTemplate(lines, total);
}

export function deriveTemplate(
  rows: never,
  accountNames: Record<string, string> | null,
): unknown {
  return deriveTemplateLinesFromBooking(rows, accountNames ?? undefined);
}

export function convertLibrary(lib: never): unknown {
  return convertLibraryToBookingTemplate(lib);
}

export function scope(template: never): unknown {
  return getTemplateScope(template);
}

export function accountGroup(account: string | null): unknown {
  return groupForAccount(account);
}

export function libraryGroup(t: never): unknown {
  return libraryTemplateGroup(t);
}

export function libraryCategory(lines: never): unknown {
  return deriveLibraryCategory(lines);
}

export function sourceType(category: never): unknown {
  return sourceTypeForTemplateCategory(category);
}
