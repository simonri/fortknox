"use client";

import type {
  BankFileDuplicateInfo,
  BankFileParseResult,
} from "@/lib/import/bank-file/types";
import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/import/BankFilePreviewStep.tsx (import_export.web.02)
 * for the import page (import_export.web.01), with its props. Rendering it throws until its chunk ports it.
 * Row: docs/port/manifest/stubs/import_export.csv.
 */
interface BankFilePreviewStepProps {
  parseResult: BankFileParseResult;
  duplicateInfo?: BankFileDuplicateInfo | null;
  /**
   * The company card the statement is imported to. The rows arrive in the
   * stored sign (a purchase negative); the switch says whether the file
   * printed purchases as plus, which flips every row.
   */
  card?: { name: string; ledger_account: string } | null;
  cardSignsFlipped?: boolean;
  onCardSignsFlippedChange?: (flipped: boolean) => void;
  onContinue: () => void;
  onBack: () => void;
}

export default function BankFilePreviewStep(
  _props: BankFilePreviewStepProps,
): never {
  throw new PortStub("src/components/import/BankFilePreviewStep.tsx:default");
}
