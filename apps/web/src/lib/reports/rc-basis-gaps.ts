/**
 * Web copy of the row Accounted's src/lib/reports/rc-basis-gaps.ts (reports.api.07) answers: one momssats of a
 * verifikat whose fiktiv moms lacks its basis. The scan is the API's (GET /reports/vat-declaration/rc-basis-gaps).
 */
type RcOutputAccount = "2614" | "2624" | "2634";

export interface RcBasisGap {
  entryId: string;
  voucherNumber: number;
  voucherSeries: string;
  entryDate: string;
  description: string;
  rcOutputAccount: RcOutputAccount;
  rcOutputAmount: number;
  expectedBasisAmount: number;
  /** The part of expectedBasisAmount the verifikat does not report: what Korrigera adds. */
  missingBasisAmount: number;
  rate: number;
}
