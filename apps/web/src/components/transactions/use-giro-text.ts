// Port of Accounted's src/components/transactions/use-giro-text.ts (banking.web.11; ported early by banking.delta.01).
import { useTranslations } from "use-intl";
import {
  type GiroCounterparty,
  giroSentence,
  giroShortLabel,
} from "@/lib/transactions/giro-counterparty";

/**
 * The words for a giro reading (lib/transactions/giro-counterparty, crm#1204):
 * a short label beside the row's text and the drawer's sentence.
 */
export function useGiroText() {
  const t = useTranslations("tx_inbox_card");
  return {
    short: (reading: GiroCounterparty): string => {
      const label = giroShortLabel(reading);
      return typeof label === "string" ? label : t(label.key, label.values);
    },
    sentence: (reading: GiroCounterparty): string => {
      const message = giroSentence(reading);
      return t(message.key, message.values);
    },
  };
}
