"use client";

// Port of Accounted's src/components/skills/ConnectionMark.tsx.

import { useTranslations } from "use-intl";
import {
  BuildingLibraryIcon,
  DocumentTextIcon,
  GlobeAltIcon,
} from "@/components/icons";
import type { AgentConnection } from "@/lib/agent-skills/agents";
import { cashAccountLogoUrl } from "@/lib/cash-accounts/labels";
import { useCashAccounts } from "@/lib/reference-data/hooks";
import { GmailMark } from "./GmailMark";
import styles from "./skills.module.css";

export /** A connection with its brand mark: the company's bank, Skatteverket, Peppol, or what lives in the AI. */
function ConnectionMark({ kind }: { kind: AgentConnection }) {
  const { cashAccounts } = useCashAccounts({ enabledOnly: true });
  const bank = cashAccounts
    .map(cashAccountLogoUrl)
    .find((url): url is string => !!url);
  if (kind === "skatteverket")
    return <BuildingLibraryIcon className="h-4 w-4" aria-hidden />;
  if (kind === "mail") return <GmailMark />;
  if (kind === "bank")
    return bank ? (
      <img src={bank} alt="" />
    ) : (
      <BuildingLibraryIcon className="h-4 w-4" aria-hidden />
    );
  if (kind === "peppol")
    return <DocumentTextIcon className="h-4 w-4" aria-hidden />;
  return <GlobeAltIcon className="h-4 w-4" aria-hidden />;
}

/** The sources an agent works with, as a row of small marks on its card. */
export function SourceMarks({
  connections,
}: {
  connections: readonly AgentConnection[];
}) {
  const t = useTranslations("skills_registry");
  if (connections.length === 0) return null;
  return (
    <span className={styles.marks}>
      {connections.map((c) => (
        <span key={c} className={styles.mark} title={t(`conn_${c}`)}>
          <ConnectionMark kind={c} />
        </span>
      ))}
    </span>
  );
}
