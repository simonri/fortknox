// Port of Accounted's src/components/support/SupportDialogHost.tsx.

import { useState } from "react";
import { SupportLink } from "@/components/ui/support-link";
import { useSearchParams } from "@/lib/navigation/use-search-params";

/**
 * Opens the support dialog from a deep link (`?support=1`). The reply nudge
 * mail from the desk points here, so a customer who left the app lands on
 * the conversation, not on a page with a menu to find. The param is cleared
 * with history.replaceState, never a navigation, so nothing remounts.
 */
export function SupportDialogHost() {
  const params = useSearchParams();
  // Read once at mount: the nudge mail lands on a full page load, and a later
  // in-app navigation carrying the param is not a case worth an effect.
  const [open, setOpen] = useState(() => params.get("support") === "1");

  function handleOpenChange(next: boolean) {
    setOpen(next);
    if (!next && typeof window !== "undefined") {
      const url = new URL(window.location.href);
      if (url.searchParams.has("support")) {
        url.searchParams.delete("support");
        // The entry keeps its state: TanStack Router's history reads its own keys from it.
        window.history.replaceState(
          window.history.state,
          "",
          url.pathname + (url.search || "") + url.hash,
        );
      }
    }
  }

  // The mail's link leads to the staff's answer, so the tickets, never the AI assistant.
  return (
    <SupportLink
      variant="hidden"
      open={open}
      onOpenChange={handleOpenChange}
      assistant={false}
    />
  );
}
