import { Button } from "@fortknox/ui/components/button";
import { Link } from "@tanstack/react-router";
import { useTranslations } from "use-intl";
import { StandaloneMessage } from "@/components/standalone/StandalonePage";

/**
 * Accounted's src/app/not-found.tsx (web_shell.web.06), the root route's notFoundComponent.
 *
 * An address no route answers, outside the app shell: the standalone frame
 * of the sign-in pages with what happened, why, and the way back.
 * Server-rendered from `common` alone (the root serves only
 * ROOT_CLIENT_NAMESPACES to client code).
 */
export function NotFound() {
  const t = useTranslations("common");
  return (
    <StandaloneMessage
      width="auth"
      title={t("page_not_found")}
      body={t("not_found_hint")}
    >
      <Button asChild variant="outline" size="lg" className="w-full">
        <Link to="/">{t("back_home")}</Link>
      </Button>
    </StandaloneMessage>
  );
}
