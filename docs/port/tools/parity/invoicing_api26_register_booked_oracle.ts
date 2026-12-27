/**
 * Oracle for invoicing.api.26 part 1: lib/invoices/register-booked-invoice.ts. The plan reads through a client that
 * answers each table from the case, the invoices reads in the order the plan makes them. Recorded by
 * docs/port/tools/parity/record_invoicing_api26_register_booked.py.
 */

import type { SupabaseClient } from "@supabase/supabase-js";
import {
  type BookedInvoiceVoucherLine,
  deriveInvoiceVatFromVoucher,
  planBookedInvoiceRegistration,
  type RegisterBookedInvoiceInput,
  RegisterBookedInvoiceInputSchema,
  receivableForeignCurrency,
  receivableInCurrency,
  receivableNetDebit,
} from "@/lib/invoices/register-booked-invoice";

interface Books {
  customer: unknown;
  settings: unknown;
  number: unknown[];
  holder: unknown[];
  issued: unknown[];
  voucher: unknown;
  lines: unknown[];
}

function client(books: Books): SupabaseClient {
  const answers: Record<string, unknown[]> = {
    customers: [books.customer],
    company_settings: [books.settings],
    invoices: [books.number, books.holder, books.issued],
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

export function plan(books: Books, input: RegisterBookedInvoiceInput) {
  return planBookedInvoiceRegistration(client(books), "c-1", input, {
    today: "2026-03-10",
  });
}

export function voucherShape(lines: BookedInvoiceVoucherLine[], total: number) {
  return {
    net: receivableNetDebit(lines),
    currency: receivableForeignCurrency(lines),
    inEuro: receivableInCurrency(lines, "EUR"),
    vat: deriveInvoiceVatFromVoucher(lines, total),
  };
}

export function inputIssues(value: unknown) {
  const parsed = RegisterBookedInvoiceInputSchema.safeParse(value);
  return parsed.success
    ? parsed.data
    : parsed.error.issues.map(({ code, path, message }) => ({
        code,
        path,
        message,
      }));
}
