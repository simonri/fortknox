"use client";

import { AlertCircle, Check, FileWarning, Loader2 } from "lucide-react";
import type { ExtractionStatus as ExtractionState } from "@/lib/hooks/use-document-extraction";
import { cn } from "@/lib/utils";

interface Props {
  status: ExtractionState;
  elapsedMs?: number;
  className?: string;
}

// Inline status indicator for an AI extraction in flight. Sits next to a
// freshly-attached document in upload flows. Five visual states map to the
// useDocumentExtraction hook output. "disabled" renders nothing: the free
// tier has no AI extraction and shouldn't see scary UI.
//
// Copy is intentionally short and Swedish. The status changes inline; the
// layout doesn't shift between states (icon + single line).
export default function ExtractionStatus({
  status,
  elapsedMs = 0,
  className,
}: Props) {
  if (status === "idle" || status === "disabled") return null;

  const slow = elapsedMs > 8_000;

  if (status === "running") {
    return (
      <span
        className={cn(
          "inline-flex items-center gap-1.5 text-xs text-muted-foreground",
          className,
        )}
      >
        <Loader2 className="h-3.5 w-3.5 animate-spin" />
        {slow ? "Tar lite längre än vanligt…" : "Läser dokumentet…"}
      </span>
    );
  }

  if (status === "succeeded") {
    return (
      <span
        className={cn(
          "inline-flex items-center gap-1.5 text-xs text-success",
          className,
        )}
      >
        <Check className="h-3.5 w-3.5" />
        Inläst av AI
      </span>
    );
  }

  if (status === "unsupported") {
    return (
      <span
        className={cn(
          "inline-flex items-center gap-1.5 text-xs text-muted-foreground",
          className,
        )}
      >
        <FileWarning className="h-3.5 w-3.5" />
        Filtypen kan inte läsas automatiskt
      </span>
    );
  }

  // failed
  return (
    <span
      className={cn(
        "inline-flex items-center gap-1.5 text-xs text-warning",
        className,
      )}
    >
      <AlertCircle className="h-3.5 w-3.5" />
      Kunde inte läsa automatiskt: fyll i manuellt
    </span>
  );
}
