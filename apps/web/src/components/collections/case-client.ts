import { useCallback, useMemo } from "react";
import { useLocale, useTranslations } from "use-intl";
import {
  capitalizeFirst,
  type Locale,
  providerWords,
} from "@/components/collections/collections-client";
import type { CollectionsStartState } from "@/lib/collections/flags";
import type { EntryCase } from "@/lib/collections/invoice-entry";
import type { WithdrawFeeInfo } from "@/lib/collections/stages";
import { markPortStub } from "@/lib/port-stub";

/**
 * Accounted's src/components/collections/case-client.ts, in part (invoicing.delta.01): the types the invoice page reads
 * and useCaseWords are real. useInvoiceCollection is a stub until invoicing.web.09 ports the file over
 * GET /invoices/{id}/collection (invoicing.api.15): it answers "cannot be read", Accounted's own neutral state, in
 * which the page shows nothing about collections.
 */

/** The fields of lib/collections/case.ts CollectionCaseView the invoice page reads. */
export type CollectionCaseView = EntryCase;

export interface InvoiceCollectionAvailability {
  start: CollectionsStartState;
  enabled: boolean;
  capability: boolean;
  sandbox: boolean;
  obligations: boolean;
  displayName: string | null;
  /** The provider's square mark (lib/collections/provider-mark.ts); null shows the initials chip. */
  markUrl: string | null;
  portalUrl: string | null;
  feeSummarySv: string | null;
  withdrawFreeDays: number | null;
  connection: {
    state: string;
    ladderMode: "off" | "staged" | null;
    ladderDaysAfterDue: number | null;
    /** The company's configured first step (the overdue banner's button label). */
    defaultStartStep: "reminder" | "collection" | null;
  } | null;
}

export interface InvoiceCollectionData {
  availability: InvoiceCollectionAvailability;
  case: CollectionCaseView | null;
  /** An open case: whether withdrawing it may cost a fee now. */
  withdrawFee: WithdrawFeeInfo | null;
}

/** t() for the collections namespace with the provider's words filled in. */
export function useCaseWords(name: string | null | undefined) {
  const t = useTranslations("collections");
  const locale = (useLocale() === "en" ? "en" : "sv") as Locale;
  const words = useMemo(() => providerWords(name, locale), [name, locale]);
  const tp = useCallback(
    (key: string, values: Record<string, string | number> = {}) =>
      capitalizeFirst(t(key, { ...words, ...values })),
    [t, words],
  );
  return { t, tp, locale, words };
}

const NOT_READ: {
  data: InvoiceCollectionData | null;
  reload: () => Promise<void>;
  setCase: (next: CollectionCaseView) => void;
  reloadAfterPayment: () => Promise<void>;
} = {
  data: null,
  reload: async () => {},
  setCase: () => {},
  reloadAfterPayment: async () => {},
};

export function useInvoiceCollection(_invoiceId: string, _enabled: boolean) {
  markPortStub(
    "src/components/collections/case-client.ts:useInvoiceCollection",
  );
  return NOT_READ;
}
