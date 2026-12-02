import { Button } from "@fortknox/ui/components/button";
import { StatusGlyph } from "@fortknox/ui/components/status-glyph";
import type { ErrorComponentProps } from "@tanstack/react-router";
import { useEffect } from "react";
import { SupportLink } from "@/components/ui/support-link";
import { captureBoundaryError } from "@/lib/analytics/client";

/**
 * The dashboard's error boundary (Accounted's src/app/(dashboard)/error.tsx), rendered by DashboardPageBoundary
 * around the `_app` layout's Outlet: an error in any dashboard page renders this inside the shell, and "Försök igen"
 * re-renders the page (Next's reset()). Errors of the shell itself go to AppError in the root layout's
 * AppOutletBoundary. The support link passes no `assistant={false}`: Fortknox's SupportLink has no assistant door
 * until web_shell.delta.02, so it opens the mail form, which is what false asked for.
 */
export function DashboardError({ error, reset }: ErrorComponentProps) {
  useEffect(() => {
    console.error("[dashboard] Unhandled error:", error);
    captureBoundaryError(error, "dashboard");
  }, [error]);

  // Stil v3 states: the error sits in the page, centered where the content
  // would be, with the red glyph, one sentence and "Försök igen".
  return (
    <section
      role="alert"
      className="mx-auto flex max-w-[560px] flex-col items-center gap-1 pb-2 pt-10 text-center animate-rise"
    >
      <StatusGlyph tone="error" size={16} className="mb-2" />
      <h2 className="text-[15px] font-medium leading-[22px] text-strong">
        Något gick fel
      </h2>
      <p className="text-[13px] text-muted-foreground">
        Ett oväntat fel uppstod. Försök igen eller{" "}
        <SupportLink variant="inline" subject="Oväntat fel">
          kontakta support
        </SupportLink>{" "}
        om problemet kvarstår.
      </p>
      <div className="mt-3">
        <Button variant="outline" size="toolbar" onClick={reset}>
          Försök igen
        </Button>
      </div>
    </section>
  );
}
