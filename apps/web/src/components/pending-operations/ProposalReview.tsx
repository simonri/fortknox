"use client";

// Part of Accounted's src/components/pending-operations/ProposalReview.tsx (agent.web.07), for /pending (agent.web.01): the
// pieces the list and the drawer's footer use are ported; the review template (ProposalReviewDrawerBody, ReviewWalk) throws
// until agent.web.07 brings the file whole.

import { Badge } from "@fortknox/ui/components/badge";
import { Button } from "@fortknox/ui/components/button";
import { LateReveal, Skeleton } from "@fortknox/ui/components/skeleton";
import type { ReactNode } from "react";
import { useTranslations } from "use-intl";
import { useViewerLock } from "@/components/ui/viewer-lock";
import { PortStub } from "@/lib/port-stub";
import type { PendingOperation } from "@/types";
import { factLabelText } from "./preview-parts";
import { missingFields, type StepPosition } from "./review-model";

/** The risk chip, an exception only: low risk is the normal case and says nothing. */
export function ReviewRisk({
  op,
  quiet = false,
}: {
  op: PendingOperation;
  quiet?: boolean;
}) {
  const t = useTranslations("pending");
  if (op.risk_level === "low") return null;
  // In a list only high risk is marked: medium is the common case there, and
  // a word on most rows says nothing (convention 5).
  if (quiet && op.risk_level !== "high") return null;
  return (
    <Badge
      variant={op.risk_level === "high" ? "destructive" : "outline"}
      className="shrink-0 font-normal"
    >
      {op.risk_level === "high" ? t("badge_high_risk") : t("badge_medium_risk")}
    </Badge>
  );
}

export interface ReviewPrimary {
  label: string;
  onClick: () => void;
  disabled?: boolean;
  /** Why it is disabled (a locked period), as the button's hover text. */
  title?: string;
}

/**
 * What the actions say before they are pressed: the consequence sentence the
 * approval consents to, or, when a required field is missing, which one. The
 * primary is then disabled; nothing else about approving changes.
 */
export function useReviewGate(
  op: PendingOperation | null,
  consequence: string,
) {
  const t = useTranslations("pending");
  const missing = op ? missingFields(op) : [];
  const note =
    missing.length > 0
      ? t("review_missing_named", {
          fields: missing.map((label) => factLabelText(label, t)).join(", "),
        })
      : consequence;
  return { blocked: missing.length > 0, note };
}

/** "Ser fel ut" (the reject dialog) and the one filled primary, in that order. */
export function ReviewActionButtons({
  primary,
  blocked,
  onReject,
  rejectDisabled,
  primaryShortcut,
}: {
  primary: ReviewPrimary;
  blocked: boolean;
  onReject: () => void;
  rejectDisabled?: boolean;
  /** The key that presses the primary on the full-page walk, announced to assistive technology. */
  primaryShortcut?: string;
}) {
  const t = useTranslations("pending");
  // A read-only member reads the proposal and walks the queue; both verdicts are locked.
  const { canWrite, lockedTitle } = useViewerLock();
  return (
    <>
      <Button
        variant="ghost"
        onClick={onReject}
        disabled={!canWrite || rejectDisabled}
        title={lockedTitle}
      >
        {t("spot_looks_wrong")}
      </Button>
      <Button
        onClick={primary.onClick}
        disabled={!canWrite || primary.disabled || blocked}
        title={lockedTitle ?? primary.title}
        aria-keyshortcuts={primaryShortcut}
      >
        {primary.label}
      </Button>
    </>
  );
}

/** Stub (agent.web.07): the template inside the Rutin drawer. */
export function ProposalReviewDrawerBody(_props: {
  op: PendingOperation;
  origin: string | null;
  retrieved: string | null;
  /** The period-lock notice, above everything. */
  banner?: ReactNode;
  /** How a resolved proposal ended (rejected why, signing step, expired), in the page's own words. */
  outcome?: ReactNode;
  historyTrailing?: ReactNode;
}): ReactNode {
  throw new PortStub(
    "src/components/pending-operations/ProposalReview.tsx:ProposalReviewDrawerBody",
  );
}

export interface ReviewQueueGroup {
  key: string;
  /** The run's band: who staged it and which day. */
  label: string;
  ops: PendingOperation[];
}

/** Skeleton of the step, in its real columns (convention 17). */
export function ReviewWalkLoading() {
  return (
    <LateReveal>
      <div className={WALK_GRID_CLASS}>
        <div className="hidden space-y-2 lg:block">
          {Array.from({ length: 6 }, (_, i) => (
            // biome-ignore lint/suspicious/noArrayIndexKey: fixed skeleton rows, never reordered
            <Skeleton key={i} className="h-[22px] w-full rounded-sm" />
          ))}
        </div>
        <div className="space-y-5">
          <div className="flex items-start gap-6 md:min-h-[4.75rem]">
            <div className="flex-1 space-y-2">
              <Skeleton className="h-7 w-2/3 rounded-sm" />
              <Skeleton className="h-4 w-1/3 rounded-sm" />
            </div>
            <Skeleton className="h-8 w-32 rounded-sm" />
          </div>
          <div className="@container">
            <div className={WALK_COLUMNS_CLASS}>
              <Skeleton className="order-last h-64 w-full rounded-lg @[700px]:order-none" />
              <div className="space-y-2">
                {Array.from({ length: 5 }, (_, i) => (
                  // biome-ignore lint/suspicious/noArrayIndexKey: fixed skeleton rows, never reordered
                  <Skeleton key={i} className="h-9 w-full rounded-sm" />
                ))}
              </div>
            </div>
          </div>
        </div>
      </div>
    </LateReveal>
  );
}

const WALK_GRID_CLASS =
  "grid grid-cols-[minmax(0,1fr)] gap-x-8 lg:grid-cols-[200px_minmax(0,1fr)]";
// The two slots of the step, in the same place for every proposal: the
// underlag on the left, what is proposed on the right, once the step is wide
// enough for both (its own width, not the window's). Narrower, the proposal
// comes first and the file after it.
const WALK_COLUMNS_CLASS =
  "grid grid-cols-[minmax(0,1fr)] items-start gap-6 @[700px]:grid-cols-[minmax(280px,5fr)_minmax(400px,6fr)] @[700px]:gap-x-8";

/** Stub (agent.web.07): the full-page review of the queue. */
export function ReviewWalk(_props: {
  groups: ReviewQueueGroup[];
  /** The proposal on screen; null once the walk is through, or when the linked one is no longer waiting. */
  op: PendingOperation | null;
  position: StepPosition;
  /** Type, who proposed it for whom, and when. */
  kicker: string;
  origin: string | null;
  retrieved: string | null;
  banner?: ReactNode;
  historyTrailing?: ReactNode;
  /** The consequence sentence, or what is missing. */
  note: string;
  blocked: boolean;
  primary: ReviewPrimary | null;
  onReject: () => void;
  rejectDisabled?: boolean;
  onStep: (id: string | null) => void;
  /** Proposals still waiting in Rutin. */
  remaining: number;
  /** The linked proposal is not waiting any more (approved or rejected elsewhere). */
  gone: boolean;
  /**
   * The last approval of the proposal on screen did not go through: the
   * server's sentence (and where to fix it) takes the consequence sentence's
   * place in the bar. The proposal still waits; the primary sends it again.
   */
  failure?: { message: string; action?: ReactNode } | null;
  /** Proposals in the queue whose last approval did not go through, and the word that says how (refused, not sent). */
  queueMarks?: ReadonlyMap<string, string>;
}): ReactNode {
  throw new PortStub(
    "src/components/pending-operations/ProposalReview.tsx:ReviewWalk",
  );
}
