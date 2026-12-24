/**
 * Oracle for purchasing.api.10: lib/supplier-invoices/register-booked.ts. The plan reads through a client that answers each
 * table from the case, the supplier_invoices reads in the order the plan makes them. Recorded by
 * docs/port/tools/parity/record_purchasing_api10.py.
 */

import type { SupabaseClient } from "@supabase/supabase-js";
import {
  type BookedSupplierInvoiceVoucherLine,
  payableDimensions,
  payableForeignCurrency,
  payableNetCredit,
  planBookedSupplierInvoiceRegistration,
  type RegisterBookedSupplierInvoiceInput,
  RegisterBookedSupplierInvoiceInputSchema,
  supplierInvoiceRowsFromVoucher,
} from "@/lib/supplier-invoices/register-booked";

interface Books {
  supplier: unknown;
  settings: unknown;
  number: unknown[];
  reference: unknown[];
  arrival: unknown[];
  voucher: unknown;
  lines: unknown[];
  holder: unknown[];
}

function client(books: Books, withArrival: boolean): SupabaseClient {
  const answers: Record<string, unknown[]> = {
    suppliers: [books.supplier],
    company_settings: [books.settings],
    supplier_invoices: [
      books.number,
      books.reference,
      ...(withArrival ? [books.arrival] : []),
      books.holder,
    ],
    journal_entries: [books.voucher],
    journal_entry_lines: [books.lines],
  };
  return {
    from(table: string) {
      const data = answers[table]?.shift();
      const chain: unknown = new Proxy(
        {},
        {
          get: (_target, key) =>
            key === "then"
              ? (resolve: (value: unknown) => void) =>
                  resolve({ data, error: null })
              : () => chain,
        },
      );
      return chain;
    },
  } as unknown as SupabaseClient;
}

export function plan(books: Books, input: RegisterBookedSupplierInvoiceInput) {
  return planBookedSupplierInvoiceRegistration(
    client(books, input.arrival_number !== undefined),
    "c-1",
    input,
  );
}

export function voucherShape(lines: BookedSupplierInvoiceVoucherLine[]) {
  const shape = supplierInvoiceRowsFromVoucher(lines);
  return {
    net: payableNetCredit(lines),
    currency: payableForeignCurrency(lines),
    shape,
    dimensions: shape.ok ? payableDimensions(lines, shape.rows) : null,
  };
}

export function inputIssues(value: unknown) {
  const parsed = RegisterBookedSupplierInvoiceInputSchema.safeParse(value);
  return parsed.success
    ? parsed.data
    : parsed.error.issues.map(({ code, path, message }) => ({
        code,
        path,
        message,
      }));
}
