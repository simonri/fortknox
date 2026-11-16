import { useTranslations } from "use-intl";
import { markPortStub } from "@/lib/port-stub";
import { cn } from "@/lib/utils";

/*
 * Stub of Accounted's src/components/branding/SourceCodeFooter.tsx (tenancy.web.01), for the login page
 * (auth.web.01). It renders Accounted's markup and repository link (the AGPL section 13 source offer must show on
 * every host); tenancy replaces it and decides Fortknox's source URL.
 */

const SOURCE_REPO_URL = "https://github.com/erp-mafia/gnubok";

export function SourceCodeFooter({ className }: { className?: string }) {
  markPortStub("src/components/branding/SourceCodeFooter.tsx:SourceCodeFooter");
  const t = useTranslations("common");
  return (
    <p className={cn("text-center text-xs text-muted-foreground", className)}>
      <a
        href={SOURCE_REPO_URL}
        target="_blank"
        rel="noopener noreferrer"
        className="underline underline-offset-2 hover:text-foreground transition-colors"
      >
        {t("source_code")}
      </a>
    </p>
  );
}
