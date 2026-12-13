"use client";

// Partial port of Accounted's src/components/bookkeeping/year-end/LossCarryforwardRegister.tsx (bookkeeping.web.10), brought
// in by bookkeeping.delta.07 for DispositionsStep. LossRegisterDeficitHint is the real port: TaxAdjustmentsCard renders it
// on every visit, and it renders nothing until the dispositions response carries a lossRegister. LossCarryforwardRegister
// is a stub (its /bookkeeping/tax-loss-carryforwards routes are not ported); DispositionsStep mounts it only while the
// response carries taxAdjustments.lossRegister, which the Fortknox closing service does not emit yet.
// Row: docs/port/manifest/stubs/bookkeeping.csv.

import { useTranslations } from "use-intl";
import type { TaxAdjustmentLossRegister } from "@/lib/bokslut/types";
import { PortStub } from "@/lib/port-stub";
import { formatCurrency } from "@/lib/utils";

/**
 * Under the tax adjustments in the year-end step: what the register gives
 * 4.14 a, and whether the figure there overrides it. Renders nothing while
 * the register is not switched on (the snapshot then has no lossRegister).
 */
export function LossRegisterDeficitHint({
  register,
}: {
  register?: TaxAdjustmentLossRegister;
}) {
  const t = useTranslations("bolagetLosses");
  if (!register?.row) return null;
  const amount = formatCurrency(register.row.deductible);
  return (
    <p className="text-xs text-muted-foreground">
      {register.overridden
        ? t("overridden", { amount })
        : t("from_register", {
            source: t(`source_${register.row.source}`),
            amount,
          })}
    </p>
  );
}

/**
 * The underskottsregister (IL 40 kap.) in the year-end step, beside the tax
 * adjustments: every year in the register, and the year being closed to
 * fill in from what the app already knows (the previous year's roll-forward,
 * its INK2, its slutskattebesked) and save. Nothing is written until the
 * user saves; saving refreshes the tax adjustments, which then prefill
 * 4.14 a from the register.
 */
export function LossCarryforwardRegister(_props: {
  periodId: string;
  onSaved: () => void;
}): never {
  throw new PortStub(
    "src/components/bookkeeping/year-end/LossCarryforwardRegister.tsx:LossCarryforwardRegister",
  );
}
