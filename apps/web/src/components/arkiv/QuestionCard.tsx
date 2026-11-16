"use client";

import type { DecisionDocument } from "@/components/arkiv/DocumentDecision";
import type { ArkivQuestion } from "@/lib/arkiv/questions";
import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/arkiv/QuestionCard.tsx (arkiv.web.01), with its props, for the question at the
 * top of the invoice inbox's rail (InvoiceInboxWorkspace, integrations_core.web.04). Rendering it throws until arkiv
 * ports it.
 */
export function decisionDocumentFor(
  _question: ArkivQuestion,
): DecisionDocument | null {
  throw new PortStub(
    "src/components/arkiv/QuestionCard.tsx:decisionDocumentFor",
  );
}

export function QuestionCard(_props: {
  question: ArkivQuestion;
  onMore?: (question: ArkivQuestion) => void;
  onAnswered?: (question: ArkivQuestion) => void;
  compact?: boolean;
}): never {
  throw new PortStub("src/components/arkiv/QuestionCard.tsx:QuestionCard");
}
