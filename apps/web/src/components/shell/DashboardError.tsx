import { Button } from "@fortknox/ui/components/button";
import type { ErrorComponentProps } from "@tanstack/react-router";
import { useEffect } from "react";
import { SupportLink } from "@/components/ui/support-link";

/**
 * The dashboard's error boundary (Accounted's src/app/(dashboard)/error.tsx), rendered by DashboardPageBoundary
 * around the `_app` layout's Outlet: an error in any dashboard page renders this inside the shell, and "Försök igen"
 * re-renders the page (Next's reset()). Errors of the shell itself go to AppError in the root layout's
 * AppOutletBoundary.
 */
export function DashboardError({ error, reset }: ErrorComponentProps) {
  useEffect(() => {
    console.error("[dashboard] Unhandled error:", error);
  }, [error]);

  return (
    <div className="flex flex-col items-center justify-center min-h-[50vh] gap-4">
      <h2 className="text-xl">Något gick fel</h2>
      <p className="text-muted-foreground text-sm max-w-md text-center">
        Ett oväntat fel uppstod. Försök igen eller{" "}
        <SupportLink variant="inline" subject="Oväntat fel">
          kontakta support
        </SupportLink>{" "}
        om problemet kvarstår.
      </p>
      <Button onClick={reset}>Försök igen</Button>
    </div>
  );
}
