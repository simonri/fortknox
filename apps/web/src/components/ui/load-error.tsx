"use client";

import { Button } from "@fortknox/ui/components/button";
import { AlertTriangle as ExclamationTriangleIcon } from "lucide-react";
import type * as React from "react";
import { useTranslations } from "use-intl";
import { EmptyState } from "@/components/ui/empty-state";

/**
 * Stub of LoadError from Accounted's src/components/ui/empty-state.tsx (web_shell.web.02, whose port is
 * apps/web/src/components/ui/empty-state.tsx), with its TS body. The Fortknox EmptyState has no `tone` yet and the
 * button kit no `toolbar` size, so it renders without the error tone at the small size; web_shell brings
 * empty-state.tsx to the pin, exports LoadError from it and deletes this file.
 */
interface LoadErrorProps {
  /** What could not load, as a sentence ("Kunde inte ladda transaktioner"). Defaults to the generic line. */
  title?: React.ReactNode;
  description?: React.ReactNode;
  onRetry: () => void;
  className?: string;
}

/**
 * A page or list that could not load (Stil v3): it says so in the page, in
 * place of the rows, with "Försök igen". Never a toast: a toast is for an
 * undoable success, and an error that vanishes leaves an empty page behind.
 */
export function LoadError({
  title,
  description,
  onRetry,
  className,
}: LoadErrorProps) {
  const tCommon = useTranslations("common");
  return (
    <EmptyState
      icon={ExclamationTriangleIcon}
      title={title ?? tCommon("load_error")}
      description={description ?? tCommon("load_error_hint")}
      className={className}
    >
      <Button variant="outline" size="sm" onClick={onRetry}>
        {tCommon("retry")}
      </Button>
    </EmptyState>
  );
}
