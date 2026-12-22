/**
 * Oracle for lib/bookkeeping/proposal.ts at f55bc8614 (bookkeeping.delta.22): everything the pure functions say about
 * one proposal. Keys the TS left undefined drop out of the JSON.
 * Recorded by docs/port/tools/parity/record_bookkeeping_proposal.py.
 */

import { getTemplateById } from "@/lib/bookkeeping/booking-templates";
import {
  type BookingProposal,
  booksSwedishInputVat,
  carriedCategory,
  categorizeArgsFor,
  categorizeBodyFor,
  categoryForAccount,
  inReverseChargeBox,
  proposalFromTemplate,
  proposalHue,
  reverseChargeBoxDispute,
  reverseChargeBoxesOf,
  reverseChargeKindOf,
  slateAccount,
  whyKeyFor,
  whyTextSv,
  withAccount,
  withReverseChargeKind,
  withUnknownVat,
} from "@/lib/bookkeeping/proposal";
import type { ReverseChargeKind } from "@/lib/bookkeeping/vat-entries";
import type { EntityType, TransactionCategory, VatTreatment } from "@/types";

export function describe(
  p: BookingProposal,
  ctx: {
    amount: number;
    kind: ReverseChargeKind;
    entityType: EntityType;
    account: string;
    vat: VatTreatment;
    lastKind: ReverseChargeKind | null;
    label: string | null;
  },
): unknown {
  const { amount, kind, entityType, account, vat, lastKind } = ctx;
  return {
    hue: proposalHue(p),
    slate: slateAccount(p),
    kindOf: reverseChargeKindOf(p) ?? null,
    boxes: reverseChargeBoxesOf(p),
    swedish: booksSwedishInputVat(p),
    dispute: reverseChargeBoxDispute(p),
    inBox: inReverseChargeBox(p, kind, amount, entityType),
    unknownVat: withUnknownVat(p),
    withAccount: withAccount(
      p,
      account,
      vat,
      amount,
      ctx.label ?? undefined,
      lastKind,
    ),
    withKind: withReverseChargeKind(p, kind, amount),
    body: categorizeBodyFor(p, {
      dimensions: { "6": "P1" },
      vatAmount: 12.5,
      inboxItemId: "inbox-1",
    }),
    args: categorizeArgsFor(p, entityType),
    whyKey: whyKeyFor(p),
    why: whyTextSv(p),
  };
}

export function category(
  account: string,
  entityType: EntityType,
  carried: TransactionCategory,
  amount: number,
): unknown {
  return {
    forAccount: categoryForAccount(account, entityType),
    carried: carriedCategory(carried, account, amount),
  };
}

export function fromTemplate(id: string): unknown {
  return proposalFromTemplate(getTemplateById(id)!, "catalog", 0.8);
}
