/**
 * Web copy of Accounted's src/lib/payments/bank-days.ts (banking.api.14), the function PaySalaryViaBankDialog reads,
 * copied ahead by salary.web.05 (row in docs/port/manifest/stubs/salary.csv); banking records it as `also web:`.
 */
import { getNextBankingDay } from "@/lib/tax/swedish-holidays";

function toIso(date: Date): string {
  return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, "0")}-${String(date.getDate()).padStart(2, "0")}`;
}

/**
 * YYYY-MM-DD of the first banking day strictly after today: the earliest
 * execution date the provider accepts. Today is the Stockholm date.
 */
export function earliestExecutionDateIso(today: string): string {
  const [year, month, day] = today.split("-").map(Number);
  return toIso(getNextBankingDay(new Date(year, month - 1, day + 1, 12)));
}
