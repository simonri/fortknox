import { useTranslations } from "use-intl";
import { NotFoundState } from "@/components/ui/empty-state";

/**
 * Accounted's src/app/(dashboard)/not-found.tsx (web_shell.web.06), rendered by DashboardPageBoundary where Next put
 * it: inside the dashboard layout, around the page.
 *
 * A page or record that does not exist, inside the panel (Stil v3 states:
 * one sentence where the content would be, and the way back) instead of the
 * framework's bare English 404.
 */
export function DashboardNotFound() {
  const t = useTranslations("common");
  return (
    <NotFoundState
      title={t("page_not_found")}
      backHref="/"
      backLabel={t("back_home")}
    />
  );
}
