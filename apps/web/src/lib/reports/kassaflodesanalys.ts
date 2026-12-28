// Web copy of the report type of Accounted's src/lib/reports/kassaflodesanalys.ts: the generator itself is
// services/api/src/api/reports/kassaflodesanalys.py.

import type { KassaflodesanalysStatement } from "./kassaflodesanalys-layout";

export type KassaflodesanalysReport = {
  fiscal_period_id: string;
  period_start: string;
  period_end: string;
  lopande: {
    resultat_efter_finansiella_poster: number;
    avskrivningar: number;
    ovriga_ej_kassaflodesposter: number;
    delta_kortfristiga_fordringar: number;
    delta_varulager: number;
    delta_kortfristiga_skulder: number;
    skatt_betald: number;
    /** Erhållna (+) and lämnade (-) koncernbidrag, 8820-8839. */
    koncernbidrag: number;
    /** Change on accounts outside every classified range, named in unclassified_accounts. */
    ovriga_poster: number;
    total: number;
  };
  investerings: {
    forvarv_anlaggningar: number;
    avyttring_anlaggningar: number;
    /** Change in kortfristiga placeringar (18xx). */
    kortfristiga_placeringar: number;
    total: number;
  };
  finansierings: {
    delta_lan: number;
    utdelningar: number;
    nyemission: number;
    erhallna_aktieagartillskott: number;
    total: number;
  };
  total_cash_flow: number;
  /** Accounts whose change is in lopande.ovriga_poster, ascending. */
  unclassified_accounts: string[];
  reconciliation: {
    opening_cash_1xxx: number;
    closing_cash_1xxx: number;
    delta_actual: number;
    delta_calculated: number;
    mismatch_amount: number;
    is_reconciled: boolean;
  };
};

/** The report with the K3 chapter 7 statement. */
export type KassaflodesanalysFullReport = KassaflodesanalysReport & {
  statement: KassaflodesanalysStatement;
};
