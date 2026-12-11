"use client";

// Stub of Accounted's src/components/bokslut/K3DisclosureEditor.tsx (closing.web.02), which the årsredovisning page
// (bookkeeping.delta.01) renders for a K3 report: rendering throws. The disclosure, equity and specification types
// come loosened from the ArsredovisningData stub (lib/bokslut/arsredovisning/types.ts). Closing replaces it with its
// port. Row: docs/port/manifest/stubs/bookkeeping.csv.

import type { ArsredovisningData } from "@/lib/bokslut/arsredovisning/types";
import { PortStub } from "@/lib/port-stub";

type Disclosures = ArsredovisningData["disclosures"];

interface K3DisclosureEditorProps {
  periodId: string;
  evaluations: NonNullable<ArsredovisningData["k3_disclosures"]>;
  answers: NonNullable<Disclosures["disclosure_answers"]>;
  equityYear: unknown;
  equityOverrides: NonNullable<Disclosures["equity_movement_overrides"]>;
  equityStatementSeparate: boolean;
  /** After a save: the narrative's new updated_at, so the page refreshes the document and the check. */
  onSaved: (updatedAt: string | null) => void;
  onDirtyChange?: (dirty: boolean) => void;
}

export function K3DisclosureEditor(_props: K3DisclosureEditorProps): never {
  throw new PortStub(
    "src/components/bokslut/K3DisclosureEditor.tsx:K3DisclosureEditor",
  );
}
