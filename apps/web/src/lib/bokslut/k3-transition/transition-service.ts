// Types-only stub of Accounted's src/lib/bokslut/k3-transition/transition-service.ts for the year-end cards
// (bookkeeping.web.10). Closing owns the file and replaces this copy with its port. Row:
// docs/port/manifest/stubs/bookkeeping.csv.

import type { TransitionSplitCandidate } from "@/lib/bokslut/assets/transition-split-service";
import type { DeferredTaxItem } from "@/lib/bokslut/tax-provision/deferred-tax-service";
import type { AccountingFrameworkSource } from "@/lib/company/accounting-framework";
import type { CreateJournalEntryLineInput } from "@/types";
import type { K3ReliefRule } from "./transition";

export interface K3TransitionRow {
  id: string;
  fiscal_period_id: string;
  deferred_tax_relief: boolean;
  relief_rules: K3ReliefRule[];
  changed_principles: string;
  journal_entry_id: string | null;
  opening_deferred_tax: number;
  deferred_tax_items: DeferredTaxItem[];
  committed_at: string | null;
}

export interface K3TransitionPeriod {
  id: string;
  name: string;
  period_start: string;
  period_end: string;
  is_closed: boolean;
  locked_at: string | null;
}

export interface K3TransitionState {
  transition: K3TransitionRow | null;
  /** Committed: its voucher is posted, or it was committed with nothing to book. */
  committed: boolean;
  /** The first K3 year; its first day is the transition date (35.7). */
  period: K3TransitionPeriod | null;
  /** The register's tangible assets from before the transition (35.18). */
  assets: TransitionSplitCandidate[];
}

export interface K3TransitionYear {
  fiscal_period_id: string;
  framework: "k2" | "k3";
  framework_source: AccountingFrameworkSource;
  framework_confirmed: boolean;
  open: boolean;
}

export interface K3TransitionPreview {
  transition_date: string;
  equity_account: string;
  deferred_tax: {
    relief: boolean;
    rate: number;
    items: DeferredTaxItem[];
    /** What the ledger holds on 2240 less 1370 at the transition (0 under 35.27: not read). */
    held: number;
    /** The opening deferred tax at the transition. */
    opening: number;
    change: number;
  };
  lines: CreateJournalEntryLineInput[];
  warnings: string[];
}
