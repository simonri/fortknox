import { useTranslations } from "use-intl";
import { cn } from "@/lib/utils";

/**
 * Discreet source-code footer line (WL-06 slice A6).
 *
 * AGPL-3.0 section 13 compliance: the running service must offer its source
 * to everyone who interacts with it over the network, so this renders on BOTH
 * default and branded hosts; never gate it on a brand. It links the canonical
 * repo.
 *
 * Fortknox: the canonical repo is Fortknox's own (the modified program this service runs), not Accounted's upstream
 * gnubok repo (docs/port/DECISIONS.md, 2026-11-16).
 */

export const SOURCE_REPO_URL = "https://github.com/simonri/fortknox";

export function SourceCodeFooter({ className }: { className?: string }) {
  const t = useTranslations("common");
  return (
    <p className={cn("text-center text-xs text-muted-foreground", className)}>
      <a
        href={SOURCE_REPO_URL}
        target="_blank"
        rel="noopener noreferrer"
        className="underline underline-offset-2 transition-colors hover:text-foreground"
      >
        {t("source_code")}
      </a>
    </p>
  );
}
