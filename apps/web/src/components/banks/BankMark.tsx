import { bankLogoUrl } from "@/lib/reconciliation/bank-logos";
import { cn } from "@/lib/utils";

/**
 * Port of Accounted's src/components/banks/BankMark.tsx (banking.web.09's row), ported ahead whole by tenancy.web.09
 * for BankPaymentsSettingsContent. bankLogoUrl is the web copy at lib/reconciliation/bank-logos.ts (Accounted's
 * lib/cash-accounts/bank-logos.ts at the pin). Row: docs/port/manifest/stubs/tenancy.csv.
 *
 * The bank's mark wherever an account or a connection is named: the account
 * to pay from, the connection row, the signing step. A small square (20px by
 * default) with the bank's logo, or nothing when the bank has none: the text
 * beside it names the bank either way.
 */
export function BankMark({
  bankName,
  size = 20,
  className,
}: {
  bankName: string | null | undefined;
  size?: number;
  className?: string;
}) {
  const src = bankLogoUrl(bankName);
  if (!src) return null;
  return (
    <span
      className={cn(
        "inline-grid shrink-0 place-items-center overflow-hidden bg-white align-middle",
        className,
      )}
      style={{ width: size, height: size }}
    >
      <img
        src={src}
        alt=""
        aria-hidden="true"
        className="h-full w-full object-contain p-[2px]"
      />
    </span>
  );
}
