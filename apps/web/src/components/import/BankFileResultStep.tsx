"use client";

import { PortStub } from "@/lib/port-stub";
import type { IngestResult } from "@/types";

/**
 * Stub of Accounted's src/components/import/BankFileResultStep.tsx (import_export.web.02)
 * for the import page (import_export.web.01), with its props. Rendering it throws until its chunk ports it.
 * Row: docs/port/manifest/stubs/import_export.csv.
 */
interface BankFileResultStepProps {
  result: IngestResult;
  onNewImport: () => void;
  /** Where "Visa transaktioner" goes: a card import opens the card's rows. */
  transactionsHref?: string;
  /** The company card imported to, when it was one. */
  card?: { name: string } | null;
}

export default function BankFileResultStep(
  _props: BankFileResultStepProps,
): never {
  throw new PortStub("src/components/import/BankFileResultStep.tsx:default");
}
