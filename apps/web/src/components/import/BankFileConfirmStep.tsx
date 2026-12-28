"use client";

import type { FileAccountMatch } from "@/lib/cash-accounts/file-account";
import type {
  BankFileDuplicateInfo,
  BankFileParseResult,
} from "@/lib/import/bank-file/types";
import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/import/BankFileConfirmStep.tsx (import_export.web.02)
 * for the import page (import_export.web.01), with its props. Rendering it throws until its chunk ports it.
 * Row: docs/port/manifest/stubs/import_export.csv.
 */
interface BankFileConfirmStepProps {
  parseResult: BankFileParseResult;
  duplicateInfo?: BankFileDuplicateInfo | null;
  /**
   * The cash account the file's own bank account already is (crm#1204): the
   * only ledgers offered, since execute refuses any other.
   */
  accountMatch?: FileAccountMatch | null;
  /**
   * The company card the statement goes to (chosen before the preview, which
   * set the sign): the only account, so no bank account is offered.
   */
  card?: { name: string; ledger_account: string } | null;
  /** Why the last import attempt failed, if it did. */
  error?: string | null;
  onExecute: (options: {
    skip_duplicates: boolean;
    auto_categorize: boolean;
    settlement_account?: string;
  }) => void;
  onBack: () => void;
  isLoading: boolean;
}

export default function BankFileConfirmStep(
  _props: BankFileConfirmStepProps,
): never {
  throw new PortStub("src/components/import/BankFileConfirmStep.tsx:default");
}
