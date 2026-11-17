"use client";

import { Button } from "@fortknox/ui/components/button";
import { useToast } from "@fortknox/ui/hooks/use-toast";
import { Eye } from "lucide-react";
import { useBranding } from "@/lib/branding/brand-context";
import { openDeferredTab } from "@/lib/browser/deferred-tab";
import { apiFetch } from "@/lib/extensions/api-fetch";
import { UUID_RE } from "@/lib/invariants/uuid";

interface DocumentViewButtonProps {
  documentId: string;
  label?: string;
  className?: string;
}

/**
 * Opens a document in the browser through the same-origin inline proxy
 * (/api/documents/:id/inline), which serves it with
 * `Content-Disposition: inline`: PDFs land in the browser's viewer and images
 * render, instead of the file dropping into the Downloads folder (#1190).
 *
 * The proxy authorizes with the caller's own client before the service-role
 * client reads the bucket, and no URL has to be minted first: navigation
 * happens straight from the click, so there is nothing for a popup blocker to
 * catch (the previous signed-URL fetch needed openDeferredTab for exactly that
 * reason). The browser's own viewer still offers saving the file.
 *
 * Fortknox (ported early by bookkeeping.web.03): the proxy is GET /documents/{id}/inline on the API's origin and
 * takes the bearer token, which a navigated tab cannot send. The tab is still opened synchronously from the click
 * (openDeferredTab, so a popup blocker answers the same way it did), the bytes are read with apiFetch, and the tab is
 * pointed at them as an object URL. A failed read shows the route's body in the tab, as the navigated tab did.
 */
export function DocumentViewButton({
  documentId,
  label = "Visa dokument",
  className,
}: DocumentViewButtonProps) {
  const { toast } = useToast();
  const { appName } = useBranding();

  const handleClick = () => {
    // documentId originates from staged preview_data (Record<string, unknown>);
    // validate the shape before interpolating into the URL so a malformed
    // payload can't point the tab at another internal endpoint.
    if (!UUID_RE.test(documentId)) {
      toast({
        title: "Ogiltigt dokument-ID",
        description: "Försök ladda om sidan eller kontakta support.",
        variant: "destructive",
      });
      return;
    }

    const tab = openDeferredTab();
    if (tab.blocked) {
      toast({
        title: "Kunde inte öppna dokumentet",
        description: `Tillåt popupfönster för ${appName} i webbläsaren och försök igen.`,
        variant: "destructive",
      });
      return;
    }

    void (async () => {
      try {
        const res = await apiFetch(`/documents/${documentId}/inline`);
        const url = URL.createObjectURL(await res.blob());
        if (!tab.navigate(url)) URL.revokeObjectURL(url);
        // The tab holds its own handle on the blob once it has loaded it; release ours after a while.
        else setTimeout(() => URL.revokeObjectURL(url), 60_000);
      } catch {
        // A network failure leaves nothing to show; no blank tab lingers.
        tab.close();
      }
    })();
  };

  return (
    <Button
      type="button"
      variant="outline"
      size="sm"
      onClick={handleClick}
      className={className}
    >
      <Eye className="mr-1.5 h-3.5 w-3.5" />
      {label}
    </Button>
  );
}
