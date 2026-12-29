"use client";

// Port of Accounted's src/components/signing/CopyLink.tsx.

import { Button } from "@fortknox/ui/components/button";
import { Input } from "@fortknox/ui/components/input";
import { useToast } from "@fortknox/ui/hooks/use-toast";
import { useTranslations } from "use-intl";
import { ClipboardDocumentIcon } from "@/components/icons";

/**
 * A signer's link as text with Kopiera beside it: for a signer no mail
 * reached. The URL is the signer's credential, so it is shown only where the
 * sender asked for it and never stored in the page beyond this render.
 */
export function CopyLink({ url, label }: { url: string; label: string }) {
  const t = useTranslations("signing");
  const { toast } = useToast();

  async function copy() {
    try {
      await navigator.clipboard.writeText(url);
      toast({ title: t("link_copied") });
    } catch {
      toast({ title: t("link_copy_failed"), variant: "destructive" });
    }
  }

  return (
    <div className="flex min-w-0 items-center gap-2">
      <Input
        readOnly
        value={url}
        aria-label={label}
        className="min-w-0 font-mono text-xs"
        onFocus={(e) => e.currentTarget.select()}
      />
      <Button type="button" variant="outline" onClick={copy}>
        <ClipboardDocumentIcon className="h-4 w-4" />
        {t("copy_link")}
      </Button>
    </div>
  );
}
