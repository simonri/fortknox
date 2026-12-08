import { cn } from "@fortknox/ui/lib/utils";
import type * as React from "react";

/**
 * Stub of DialogConsequence from Accounted's src/components/ui/dialog.tsx (web_shell.web.02, whose port is
 * packages/ui/src/components/dialog.tsx), with its TS body. web_shell brings dialog.tsx to the pin, exports it from
 * @fortknox/ui/components/dialog and deletes this file.
 *
 * The footer's left side (Stil v3): one quiet sentence that says what the
 * primary will do ("Skapar verifikat A-220", "Kan inte ångras"), so the
 * outcome is confirmed up front (design.md convention 10). It takes the free
 * space, pushing the buttons right.
 */
export const DialogConsequence = ({
  className,
  ...props
}: React.HTMLAttributes<HTMLDivElement>) => (
  <div
    data-ph-unmask=""
    className={cn(
      "mr-auto min-w-0 text-[12px] leading-4 text-muted-foreground max-sm:order-last max-sm:text-center",
      className,
    )}
    {...props}
  />
);
DialogConsequence.displayName = "DialogConsequence";
