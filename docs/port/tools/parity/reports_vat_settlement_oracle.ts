/** Oracle for the momsredovisning proposal (reports.api.09, record_reports_vat_settlement.py): whole ledgers through
 * Accounted's own in-memory company, its settlement shapes stated by the generator. */
import "./vitest_stand_in";
import {
  createFakeLedger,
  type FakeEntry,
  type FakeLedgerData,
} from "@/lib/measures/__tests__/fake-ledger";
import {
  balanceLeftToClear,
  buildVatSettlementProposal,
  restLeftToClear,
  type VatSettlementExistingEntry,
} from "@/lib/reports/vat-settlement";
import {
  proposalFingerprint,
  vatSettlementSourceId,
} from "@/lib/reports/vat-settlement-booking";
import { settlesPeriod } from "@/lib/reports/vat-settlement-match";
import type { VatPeriodType } from "@/types";

const COMPANY = "00000000-0000-4000-8000-00000000c0de";

/** The columns the proposal selects: the in-memory company answers whole rows. */
function selected(entry: VatSettlementExistingEntry) {
  const { id, status, entry_date, source_type } = entry;
  const { voucher_series, voucher_number, late_settlement } = entry;
  return {
    id,
    status,
    entry_date,
    source_type,
    voucher_series,
    voucher_number,
    ...(late_settlement ? { late_settlement } : {}),
  };
}

export async function settlementProposals(
  ledger: {
    fiscalPeriods: FakeLedgerData["fiscalPeriods"];
    chart: FakeLedgerData["chart"];
    entries: FakeEntry[];
    shaped: string[];
    lockedThrough: string | null;
  },
  periods: Array<[VatPeriodType, number, number]>,
) {
  const { supabase } = createFakeLedger({
    companyId: COMPANY,
    fiscalPeriods: ledger.fiscalPeriods,
    chart: ledger.chart,
    entries: ledger.entries,
    vatShapedEntryIds: ledger.shaped,
    extraTables: {
      company_settings: [
        {
          company_id: COMPANY,
          accounting_method: "accrual",
          bookkeeping_locked_through: ledger.lockedThrough,
        },
      ],
    },
  });
  const out = [];
  for (const [type, year, period] of periods) {
    const proposal = await buildVatSettlementProposal(
      supabase,
      COMPANY,
      type,
      year,
      period,
    );
    out.push({
      proposal: {
        ...proposal,
        existing_entries: proposal.existing_entries.map(selected),
      },
      fingerprint: proposalFingerprint(proposal),
      sourceId: vatSettlementSourceId(COMPANY, proposal.period),
    });
  }
  return out;
}

export function restLeft(
  rows: Array<{
    balance: number;
    cleared: number;
    carried: number;
    natural: number;
  }>,
) {
  return {
    alone: rows.map((r) =>
      balanceLeftToClear(r.balance, r.cleared, r.carried, r.natural),
    ),
    together: restLeftToClear(rows),
  };
}

export function settles(
  settlement: Parameters<typeof settlesPeriod>[0],
  period: Parameters<typeof settlesPeriod>[1],
) {
  return settlesPeriod(settlement, period);
}
