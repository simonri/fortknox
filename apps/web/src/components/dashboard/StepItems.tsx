"use client";

// Port of Accounted's src/components/dashboard/StepItems.tsx.

import {
  LIST_BLEED_CLASS,
  QUIET_LINK_CLASS,
  TD_CLASS,
  TH_CLASS,
} from "@fortknox/ui/components/dry-table";
import { LateReveal, Skeleton } from "@fortknox/ui/components/skeleton";
import { useContext, useEffect, useState } from "react";
import { useTranslations } from "use-intl";
import { Link } from "@/components/auth/HrefLink";
import { DoorMark, useDoorName } from "@/components/inkorg/door-icon";
import { useCompanyOptional } from "@/contexts/CompanyContext";
import { bookingScreenHref } from "@/lib/bookkeeping/booking-screen";
import { TO_BOOK_RETURN_PARAM } from "@/lib/bookkeeping/to-book";
import { formatVoucher } from "@/lib/bookkeeping/voucher-series-resolver";
import { apiFetch } from "@/lib/extensions/api-fetch";
import { INKORG_FOCUS_QUERY, INKORG_HREF } from "@/lib/inkorg/flag";
import {
  doorOf,
  type InkorgItem,
  itemHeadline,
  queueFor,
} from "@/lib/inkorg/items";
import type { IntakeSourceId } from "@/lib/intake/sources";
import {
  isAwaitingAttestInList,
  isToPayInList,
  type ListTabInvoice,
} from "@/lib/supplier-invoices/list-tabs";
import { cn, formatDate } from "@/lib/utils";
import { amountText } from "./att-gora-views";
import { StepSummarySink } from "./need-count";

/**
 * What stands behind a count row, inside its Börja step: the first few items
 * (name, date, amount, each opening the item) and "Visa alla N" to the page
 * the row leads to. Read-only, one bounded read per kind, through the read
 * the destination page makes or the predicate its count is defined by
 * (lib/worklist/categories.ts), never a new route:
 *
 *   attest              GET /api/supplier-invoices?status=unsettled, narrowed with
 *                       the Registrerade rule (lib/supplier-invoices/list-tabs)
 *   to_pay              GET /api/supplier-invoices?status=to_pay (the Att betala tab)
 *   overdue             invoices, the Förfallna rule (lib/invoices/overdue)
 *   missing_underlag    GET /api/bookkeeping/journal-entries?missing_underlag=true
 *   inbox               GET /api/extensions/ext/invoice-inbox/items?limit=200, the
 *                       read Inkommande makes, in its Behöver dig queue order
 *   bank_rows, matches  transactions not yet booked (and with a proposed match)
 *   to_book             the open bank rows Att bokföra lists (open_bank_rows),
 *                       each opening the booking screen (Att bokföra's row,
 *                       with the booking screen switched on)
 *   skattekonto         skattekonto_transactions booked at Skatteverket, no verifikat
 *   settlements, collected_payments, collection_decision, collection_attention
 *                       the collection tables, by the statuses the counts use
 *   held_documents, unclassified, field_review
 *                       the arkiv tables, by the predicates the counts use
 *   peppol_failed       the peppol_failed_invoice_ids RPC, then those invoices
 *   deadlines           open deadlines that need action or are overdue
 *   agreement_missed    agreement_obligations with status missed
 *   given               rows the page already holds (a batch, the bank consents)
 *
 * The table reads go through GET /dashboard/step-items (api.reports.step_items:
 * Accounted read them from the browser through supabase-js), with a limit of
 * STEP_ITEMS_CAP, oldest or soonest first.
 */

export type StepItemsKind =
  | "attest"
  | "to_pay"
  | "overdue"
  | "missing_underlag"
  | "inbox"
  | "bank_rows"
  | "to_book"
  | "matches"
  | "skattekonto"
  | "settlements"
  | "collected_payments"
  | "collection_decision"
  | "collection_attention"
  | "held_documents"
  | "unclassified"
  | "field_review"
  | "peppol_failed"
  | "deadlines"
  | "agreement_missed"
  | "given";

export const STEP_ITEMS_CAP = 8;

/** How many inbox items the step asks Inkommande's read for: the newest, which hold every open one of an ordinary inbox. */
const INBOX_READ_LIMIT = 200;

export interface StepItem {
  id: string;
  name: string;
  date: string | null;
  amount: number | null;
  currency: string | null;
  href: string;
  /** An inbox document: the door it came through. */
  door?: IntakeSourceId;
}

/** What a step's table tells the step's fields: the earliest date, and the sum when every item is listed. */
export interface StepItemsSummary {
  earliest: string | null;
  sum: { value: number; currency: string | null } | null;
}

export type SupplierInvoiceRow = ListTabInvoice & {
  id: string;
  supplier?: { name?: string | null } | null;
  supplier_invoice_number?: string | null;
  arrival_number?: number | null;
  total?: number | null;
  currency?: string | null;
};

/** A supplier invoice as a step item: the supplier and its invoice number, what is left to pay, the due date. */
export function supplierInvoiceItem(row: SupplierInvoiceRow): StepItem {
  const number =
    row.supplier_invoice_number?.trim() ||
    (row.arrival_number != null ? `#${row.arrival_number}` : "");
  return {
    id: row.id,
    name: [row.supplier?.name?.trim(), number].filter(Boolean).join(" · "),
    date: row.due_date ?? null,
    amount: row.remaining_amount ?? row.total ?? null,
    currency: row.currency ?? null,
    href: `/supplier-invoices/${row.id}`,
  };
}

/** Soonest first; a row without a date last. */
export function byDate(a: StepItem, b: StepItem): number {
  if (a.date === b.date) return 0;
  if (!a.date) return 1;
  if (!b.date) return -1;
  return a.date < b.date ? -1 : 1;
}

async function loadSupplierInvoices(
  kind: "attest" | "to_pay",
): Promise<StepItem[]> {
  // Att betala is asked for as the tab asks (the route narrows it); Registrerade
  // reads what is not settled, since an invoice to attest never is.
  const res = await apiFetch(
    `/supplier-invoices?status=${kind === "to_pay" ? "to_pay" : "unsettled"}`,
  );
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  const rows = ((await res.json()).data ?? []) as SupplierInvoiceRow[];
  return rows
    .filter(kind === "attest" ? isAwaitingAttestInList : isToPayInList)
    .map(supplierInvoiceItem)
    .sort(byDate);
}

async function loadMissingUnderlag(): Promise<StepItem[]> {
  const res = await apiFetch(
    `/bookkeeping/journal-entries?missing_underlag=true&limit=${STEP_ITEMS_CAP}`,
  );
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  const rows = ((await res.json()).data ?? []) as Array<{
    id: string;
    voucher_series: string | null;
    voucher_number: number | null;
    entry_date: string;
    description: string | null;
  }>;
  return rows.map((row) => ({
    id: row.id,
    name: [
      row.voucher_number != null ? formatVoucher(row) : null,
      row.description,
    ]
      .filter(Boolean)
      .join(" · "),
    date: row.entry_date,
    amount: null,
    currency: null,
    href: `/bookkeeping/${row.id}`,
  }));
}

/**
 * The Inkommande address that opens one document in its focus view
 * (InkorgPage reads `fokus`), with the list to return to when it was opened
 * from Att bokföra (`tillbaka`, InkorgPage reads it through toBookReturnPath).
 */
export function inboxFocusHref(
  href: string,
  id: string,
  back?: string | null,
): string {
  if (href !== INKORG_HREF) return href;
  const params = new URLSearchParams({ [INKORG_FOCUS_QUERY]: id });
  if (back) params.set(TO_BOOK_RETURN_PARAM, back);
  return `${INKORG_HREF}?${params}`;
}

/** An inbox item as a step item: what it is, the door it came through, when it came in, the amount read off it. */
export function inboxStepItem(item: InkorgItem, href: string): StepItem {
  const head = itemHeadline(item);
  return {
    id: item.id,
    name: head.name ?? item.email_from?.trim() ?? "",
    date: item.created_at,
    amount: head.amount,
    currency: head.amount == null ? null : head.currency,
    href: inboxFocusHref(href, item.id),
    door: doorOf(item),
  };
}

async function loadInbox(href: string): Promise<StepItem[]> {
  const res = await apiFetch(
    `/extensions/ext/invoice-inbox/items?limit=${INBOX_READ_LIMIT}`,
  );
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  const json = (await res.json()) as { data?: { items?: InkorgItem[] } };
  // Behöver dig, in the order Inkommande walks it: the step's first row is the one the primary opens.
  return queueFor(json.data?.items ?? [], { kind: "need" }).map((item) =>
    inboxStepItem(item, href),
  );
}

type Row = Record<string, unknown>;
const text = (value: unknown): string =>
  typeof value === "string" ? value.trim() : "";
const num = (value: unknown): number | null => {
  const n =
    typeof value === "number"
      ? value
      : typeof value === "string" && value !== ""
        ? Number(value)
        : Number.NaN;
  return Number.isFinite(n) ? n : null;
};
const one = (value: unknown): Row | null =>
  Array.isArray(value)
    ? ((value[0] as Row | undefined) ?? null)
    : ((value as Row | null) ?? null);
const joined = (...parts: unknown[]): string =>
  parts.map(text).filter(Boolean).join(" · ");

/** An invoice embedded in a row (its number and its customer). */
const invoiceName = (invoice: unknown): string => {
  const inv = one(invoice);
  return joined(one(inv?.customer)?.name, inv?.invoice_number);
};

/**
 * The page a booking screen opened from a step returns to: the view the step
 * was opened in, Börja on its step included, so the person goes on from the
 * same place (safeReturnPath keeps any view of Hem).
 */
function stepBack(): string {
  return `${window.location.pathname}${window.location.search}`;
}

/** One table row as a step item, per kind. `href` is the page the row leads to. */
const FROM_TABLES: Partial<
  Record<StepItemsKind, (r: Row, href: string) => Omit<StepItem, "id">>
> = {
  overdue: (r) => ({
    name: [one(r.customer)?.name, r.invoice_number].filter(Boolean).join(" · "),
    date: (r.due_date as string | null) ?? null,
    amount: num(r.remaining_amount) ?? num(r.total),
    currency: (r.currency as string | null) ?? null,
    href: `/invoices/${r.id}`,
  }),
  to_book: (r) => ({
    ...bankRow(r),
    href: bookingScreenHref(
      { kind: "transaction", transactionId: String(r.id), account: null },
      stepBack(),
    ),
  }),
  bank_rows: (r) => ({
    ...bankRow(r),
    href: `/transactions?highlight=${r.id}`,
  }),
  matches: (r) => ({ ...bankRow(r), href: `/transactions?highlight=${r.id}` }),
  skattekonto: (r, href) => ({
    name: text(r.transaktionstext),
    date: text(r.transaktionsdatum) || null,
    amount: num(r.belopp_skatteverket),
    currency: null,
    href,
  }),
  settlements: (r) => ({
    name: text(r.bank_reference) || text(r.provider_settlement_ref),
    date: text(r.payment_date) || null,
    amount: num(r.amount),
    currency: text(r.currency) || null,
    href: `/invoices/settlements?settlement=${r.id}`,
  }),
  collected_payments: (r) => ({
    name: invoiceName(r.invoice) || text(r.provider_payment_ref),
    date: text(r.paid_at) || null,
    amount: num(r.total),
    currency: null,
    href: `/invoices/settlements?payment=${r.id}`,
  }),
  collection_decision: collectionCase,
  collection_attention: collectionCase,
  held_documents: (r) => ({
    name: text(r.file_name),
    date: text(r.created_at) || null,
    amount: null,
    currency: null,
    href: `/arkiv/dokument/${r.id}`,
  }),
  unclassified: (r, href) => {
    const doc = one(r.document_attachments);
    return {
      name: text(doc?.file_name),
      date: text(doc?.created_at) || text(r.created_at) || null,
      amount: null,
      currency: null,
      href,
    };
  },
  field_review: (r, href) => ({
    name: text(one(r.document)?.file_name),
    date: text(r.created_at) || null,
    amount: null,
    currency: null,
    href,
  }),
  peppol_failed: (r) => ({
    name: joined(one(r.customer)?.name, r.invoice_number),
    date: text(r.invoice_date) || null,
    amount: num(r.total),
    currency: text(r.currency) || null,
    href: `/invoices/${r.id}`,
  }),
  deadlines: (r, href) => ({
    name: text(r.title),
    date: text(r.due_date) || null,
    amount: null,
    currency: null,
    href,
  }),
  agreement_missed: (r, href) => {
    const agreement = one(r.agreement);
    return {
      name: joined(agreement?.counterparty_name, agreement?.title),
      date: text(r.due_on) || null,
      amount: num(r.amount),
      currency: text(r.currency) || null,
      href: r.agreement_id ? `/arkiv/avtal/${r.agreement_id}` : href,
    };
  },
};

function bankRow(r: Row): Omit<StepItem, "id" | "href"> {
  return {
    name: text(r.description),
    date: text(r.date) || null,
    amount: num(r.amount),
    currency: text(r.currency) || null,
  };
}

function collectionCase(r: Row, href: string): Omit<StepItem, "id"> {
  return {
    name: invoiceName(r.invoice) || text(r.provider_case_number),
    date: text(r.next_action_date) || null,
    amount: num(r.outstanding_total),
    currency: text(r.currency) || null,
    href: r.invoice_id ? `/invoices/${r.invoice_id}` : href,
  };
}

async function loadFromTables(
  kind: StepItemsKind,
  href: string,
): Promise<StepItem[]> {
  const item = FROM_TABLES[kind];
  if (!item) return [];
  const res = await apiFetch(`/dashboard/step-items?kind=${kind}`);
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  const rows = ((await res.json()).data ?? []) as Row[];
  return rows.map((r) => ({ id: String(r.id), ...item(r, href) }));
}

/** The earliest date among the items, and their sum when all of them are listed in one currency. */
export function summarize(
  items: readonly StepItem[],
  total: number,
): StepItemsSummary {
  const dates = items
    .map((item) => item.date?.slice(0, 10))
    .filter((d): d is string => !!d);
  const earliest =
    dates.length > 0 ? dates.reduce((min, d) => (d < min ? d : min)) : null;
  const complete = items.length > 0 && items.length >= total;
  const currencies = new Set(items.map((item) => item.currency ?? "SEK"));
  const sum =
    complete &&
    currencies.size === 1 &&
    items.every((item) => item.amount != null)
      ? {
          value:
            Math.round(
              items.reduce((acc, item) => acc + (item.amount as number), 0) *
                100,
            ) / 100,
          currency: [...currencies][0],
        }
      : null;
  return { earliest, sum };
}

/** Which word heads the date column: when it falls due, when it came in, else the date. */
const DATE_HEAD: Partial<Record<StepItemsKind, "fact_due" | "col_arrived">> = {
  attest: "fact_due",
  to_pay: "fact_due",
  overdue: "fact_due",
  deadlines: "fact_due",
  agreement_missed: "fact_due",
  given: "fact_due",
  inbox: "col_arrived",
  held_documents: "col_arrived",
  unclassified: "col_arrived",
  field_review: "col_arrived",
};

/** The kinds that are never money: their table has no amount column. */
const NO_AMOUNT: ReadonlySet<StepItemsKind> = new Set([
  "missing_underlag",
  "held_documents",
  "unclassified",
  "field_review",
  "deadlines",
]);

export function StepItems({
  kind,
  total,
  href,
  items: given,
}: {
  kind: StepItemsKind;
  total: number;
  href: string;
  /** kind 'given': the rows, which the page already holds. */
  items?: StepItem[];
}) {
  const t = useTranslations("hem");
  const tCommon = useTranslations("common");
  // An unread document is named as Inkommande names it.
  const tInkorg = useTranslations("inkorg");
  const doorName = useDoorName();
  const companyId = useCompanyOptional()?.company?.id ?? null;
  const tellStep = useContext(StepSummarySink);
  const [state, setState] = useState<
    | { status: "loading" }
    | { status: "error" }
    | { status: "ready"; items: StepItem[] }
  >({ status: "loading" });
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    if (kind === "given") return;
    let live = true;
    const load: Promise<StepItem[]> =
      kind === "missing_underlag"
        ? loadMissingUnderlag()
        : kind === "attest" || kind === "to_pay"
          ? loadSupplierInvoices(kind)
          : kind === "inbox"
            ? loadInbox(href)
            : companyId
              ? loadFromTables(kind, href)
              : Promise.reject(new Error("no company"));
    load
      .then((items) => {
        if (live) setState({ status: "ready", items });
      })
      .catch(() => {
        if (live) setState({ status: "error" });
      });
    return () => {
      live = false;
    };
  }, [kind, companyId, attempt, href]);

  const ready =
    kind === "given"
      ? (given ?? [])
      : state.status === "ready"
        ? state.items
        : null;
  // The step's fields say the earliest date and, when every item is listed, the sum.
  useEffect(() => {
    if (ready && tellStep) tellStep(summarize(ready, total));
    // The list is replaced as a whole when it is read again.
  }, [ready, total]);

  if (!ready && state.status === "loading") {
    return (
      <LateReveal>
        <div className={LIST_BLEED_CLASS} aria-busy="true">
          {[1, 2, 3, 4].map((i) => (
            <div
              key={i}
              className="flex h-11 items-center justify-between gap-4 border-b-hairline px-2"
            >
              <Skeleton className="h-4 w-56" />
              <Skeleton className="h-4 w-20" />
            </div>
          ))}
        </div>
      </LateReveal>
    );
  }
  if (!ready) {
    return (
      <p className="text-[13px] text-muted-foreground">
        {t("step_items_failed")}{" "}
        <button
          type="button"
          className="text-foreground underline underline-offset-[3px]"
          onClick={() => {
            setState({ status: "loading" });
            setAttempt((n) => n + 1);
          }}
        >
          {tCommon("retry")}
        </button>
      </p>
    );
  }
  if (ready.length === 0) {
    // The count and the list are two reads: one that finds nothing says so and points at the page.
    return (
      <p className="text-[13px] text-muted-foreground">
        {t("step_items_empty")}{" "}
        <Link
          href={href}
          className="text-foreground underline underline-offset-[3px]"
        >
          {t("step_open")}
        </Link>
      </p>
    );
  }

  const shown = ready.slice(0, STEP_ITEMS_CAP);
  const dateHead = t(DATE_HEAD[kind] ?? "fact_date");
  const withAmount =
    !NO_AMOUNT.has(kind) && shown.some((item) => item.amount != null);
  const withDoor = shown.some((item) => item.door);
  return (
    <div className={LIST_BLEED_CLASS}>
      <table className="w-full border-collapse text-sm">
        <thead>
          <tr>
            <th className={TH_CLASS}>{t("col_what")}</th>
            {withDoor && (
              <th className={cn(TH_CLASS, "max-sm:hidden")}>{t("col_door")}</th>
            )}
            <th className={cn(TH_CLASS, "max-sm:hidden")}>{dateHead}</th>
            {withAmount && (
              <th className={cn(TH_CLASS, "text-right")}>{t("col_amount")}</th>
            )}
          </tr>
        </thead>
        <tbody>
          {shown.map((item) => (
            <tr key={item.id} className="group relative hover:bg-secondary/35">
              <td className={cn(TD_CLASS, "max-w-0")} data-ph-mask="">
                <span className="flex min-w-0 items-center gap-2">
                  {/* On a phone the door is its mark beside the name; from sm up it has a column with its name. */}
                  {item.door && (
                    <span
                      className="shrink-0 sm:hidden"
                      title={doorName(item.door)}
                    >
                      <DoorMark door={item.door} />
                    </span>
                  )}
                  {/* The name is the link, stretched over the row: one tab stop, the whole row to press. */}
                  <Link
                    href={item.href}
                    className="min-w-0 truncate text-strong after:absolute after:inset-0 focus-visible:outline-none focus-visible:after:ring-2 focus-visible:after:ring-inset focus-visible:after:ring-ring/70"
                  >
                    {item.name ||
                      (item.door
                        ? tInkorg("row_unknown")
                        : t("step_item_unnamed"))}
                  </Link>
                </span>
              </td>
              {withDoor && (
                <td
                  className={cn(
                    TD_CLASS,
                    "w-px whitespace-nowrap max-sm:hidden",
                  )}
                >
                  {item.door && (
                    <span className="flex items-center gap-2 text-muted-foreground">
                      <DoorMark door={item.door} />
                      {doorName(item.door)}
                    </span>
                  )}
                </td>
              )}
              <td
                className={cn(
                  TD_CLASS,
                  "date-figures w-px whitespace-nowrap text-muted-foreground max-sm:hidden",
                )}
              >
                {item.date ? formatDate(item.date) : ""}
              </td>
              {withAmount && (
                <td
                  className={cn(
                    TD_CLASS,
                    "w-px whitespace-nowrap pl-4 text-right tabular-nums",
                  )}
                >
                  {item.amount == null
                    ? ""
                    : amountText({
                        value: item.amount,
                        currency: item.currency,
                      })}
                </td>
              )}
            </tr>
          ))}
        </tbody>
      </table>
      {(total > shown.length || ready.length > shown.length) && (
        <p className="px-2 pt-3">
          <Link href={href} className={QUIET_LINK_CLASS}>
            {t("step_items_all", { count: Math.max(total, ready.length) })}
          </Link>
        </p>
      )}
    </div>
  );
}
