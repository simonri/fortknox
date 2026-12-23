/**
 * Oracle for the owner values bookkeeping.api.13 copied as stubs (RULINGS 1): safeParse of the closing and agent body
 * schemas its routes read, the constants and refusals beside them, and rosterFromRoles.
 * Recorded by record_bookkeeping_api13.py; nothing here is Accounted code.
 */

import { NeDeclarationInputsSchema } from "@/lib/bokslut/enskild-firma/declaration-inputs";
import { EfDeclarationNotApplicableError } from "@/lib/bokslut/enskild-firma/ef-declaration-preview";
import { ForenklatArsbokslutInputsUpdateSchema } from "@/lib/bokslut/forenklat-arsbokslut/schemas";
import { K3_RELIEF_RULE_CODES } from "@/lib/bokslut/k3-transition/transition";
import {
  K3TransitionPostingSchema,
  StartK3TransitionSchema,
  UpdateK3TransitionSchema,
} from "@/lib/bokslut/k3-transition/transition-service";
import {
  BookFinanceLeaseYearSchema,
  CreateFinanceLeaseSchema,
  FINANCE_LEASE_DEFAULT_ACCOUNTS,
} from "@/lib/bokslut/leasing/schemas";
import { SaveLossCarryforwardSchema } from "@/lib/bokslut/loss-carryforward/schemas";
import {
  BookContractRevenueSchema,
  ContractRevenueSettingsSchema,
  ContractSchema,
} from "@/lib/bokslut/pagaende-arbeten/schemas";
import { stockCountPdfFilename } from "@/lib/bokslut/stock-count/pdf";
import * as stockCount from "@/lib/bokslut/stock-count/schemas";
import { STOCK_CATEGORIES } from "@/lib/bokslut/stock-count/valuation";
import {
  DeferredTaxAssessmentSchema,
  DeferredTaxNotApplicableError,
} from "@/lib/bokslut/tax-provision/deferred-tax-service";
import { rosterFromRoles } from "@/lib/bolaget/roster";
import * as review from "@/lib/booking-review/match";
import { proposalFacts } from "@/lib/booking-review/proposals";
import { BookingReviewRuleInputSchema } from "@/lib/booking-review/rules";
import {
  REPLAN_NEEDS_A_CHANGE,
  ReplanAccrualFields,
  replanChangesSomething,
} from "@/lib/operations/accrual-schedules";

type AnySchema = {
  safeParse: (v: unknown) => {
    success: boolean;
    data?: unknown;
    error?: {
      issues: { code: string; path: PropertyKey[]; message: string }[];
    };
  };
};

const SCHEMAS: Record<string, AnySchema> = {
  BankIdStockCountSchema: stockCount.BankIdStockCountSchema,
  BookContractRevenueSchema,
  BookFinanceLeaseYearSchema,
  BookingReviewRuleInputSchema,
  ContractRevenueSettingsSchema,
  ContractSchema,
  CreateFinanceLeaseSchema,
  DeferredTaxAssessmentSchema,
  ForenklatArsbokslutInputsUpdateSchema,
  K3TransitionPostingSchema,
  NeDeclarationInputsSchema,
  ReplanAccrualFields,
  SaveLossCarryforwardSchema,
  SaveStockCountSchema: stockCount.SaveStockCountSchema,
  SignStockCountSchema: stockCount.SignStockCountSchema,
  StartK3TransitionSchema,
  UpdateK3TransitionSchema,
};

export function parse(name: string, body: string): unknown {
  const result = SCHEMAS[name].safeParse(JSON.parse(body));
  if (result.success)
    return { data: JSON.stringify(result.data ?? null), issues: [] };
  return {
    data: null,
    issues: result.error!.issues.map((i) => ({
      code: i.code,
      path: i.path,
      message: i.message,
    })),
  };
}

export function replanChanges(body: string): boolean {
  return replanChangesSomething(JSON.parse(body));
}

export function roster(roles: unknown, existing: unknown): unknown {
  return rosterFromRoles(
    roles as Parameters<typeof rosterFromRoles>[0],
    existing as Parameters<typeof rosterFromRoles>[1],
  );
}

export function reviewVatClasses(lines: unknown): unknown {
  return review.vatClassesFromLines(
    lines as Parameters<typeof review.vatClassesFromLines>[0],
  );
}

export function reviewMatches(
  rules: unknown,
  lines: unknown,
  rows: unknown,
): unknown {
  const facts = review.factsFromLines(
    lines as Parameters<typeof review.factsFromLines>[0],
    (rows as Parameters<typeof review.bankRowFacts>[0][]).map(
      review.bankRowFacts,
    ),
  );
  return {
    facts,
    matched: review.matchBookingReviewRules(
      rules as Parameters<typeof review.matchBookingReviewRules>[0],
      facts,
    ),
  };
}

export function reviewProposalFacts(proposal: unknown, tx: unknown): unknown {
  return proposalFacts(
    proposal as Parameters<typeof proposalFacts>[0],
    tx as Parameters<typeof proposalFacts>[1],
  );
}

export function ownerValues(): Record<string, unknown> {
  const deferredTax = new DeferredTaxNotApplicableError();
  const efDeclaration = new EfDeclarationNotApplicableError("aktiebolag");
  return {
    FINANCE_LEASE_DEFAULT_ACCOUNTS,
    K3_RELIEF_RULE_CODES,
    REPLAN_NEEDS_A_CHANGE,
    STOCK_CATEGORIES,
    STOCK_COUNT_MAX_ROWS: stockCount.STOCK_COUNT_MAX_ROWS,
    stockCountPdfFilename: stockCountPdfFilename("2026-12-31"),
    deferredTaxNotApplicable: [deferredTax.code, deferredTax.message],
    efDeclarationNotApplicable: [efDeclaration.code, efDeclaration.message],
  };
}
