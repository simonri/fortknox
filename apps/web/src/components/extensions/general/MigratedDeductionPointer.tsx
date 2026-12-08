"use client";

import { QUIET_LINK_CLASS } from "@fortknox/ui/components/dry-table";
import { Link } from "@tanstack/react-router";
import { useTranslations } from "use-intl";
import { useMigratedDeductionStatus } from "./use-migrated-deduction";

/**
 * One quiet line on /invoices/rot-rut for companies that moved from Visma:
 * their invoices only become requestable here after the deduction step on
 * /import (MigratedDeductionCard).
 */
export default function MigratedDeductionPointer() {
  const t = useTranslations("migrated_deduction");
  const status = useMigratedDeductionStatus();
  if (!status?.applicable) return null;
  return (
    <p className="text-xs text-muted-foreground">
      {t.rich("pointer", {
        link: (chunks) => (
          <Link to={"/import" as string} className={QUIET_LINK_CLASS}>
            {chunks}
          </Link>
        ),
      })}
    </p>
  );
}
