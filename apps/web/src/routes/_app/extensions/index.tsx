import { PageHeader } from "@fortknox/ui/components/page-header";
import { useSuspenseQuery } from "@tanstack/react-query";
import { createFileRoute } from "@tanstack/react-router";
import { useTranslations } from "use-intl";
import ExtensionCard from "@/components/extensions/ExtensionCard";
import {
  type ExtensionCatalog,
  extensionCatalogQuery,
  getAllExtensions,
} from "@/lib/extensions/catalog";

/**
 * Accounted's src/app/(dashboard)/extensions/page.tsx. The extensions come from GET /extensions/catalog.
 *
 * Accounted names Kopplingar as the parent page in the header (`parent={{ label: tSettings('connections'), href:
 * '/settings/connections' }}`, V7 coverage); that arrives with web_shell's PageHeader delta (FOLLOWUPS).
 */
export const Route = createFileRoute("/_app/extensions/")({
  component: ExtensionsPage,
});

function ExtensionsPage() {
  const t = useTranslations("extensions");
  const catalog = useSuspenseQuery(extensionCatalogQuery())
    .data as ExtensionCatalog;
  const extensions = getAllExtensions(catalog);

  return (
    <div className="space-y-8">
      <PageHeader title={t("page_title")} />

      <section>
        <h2 className="text-sm text-muted-foreground mb-4">
          {t("sector_general_name")}
        </h2>
        <div className="grid grid-cols-1 md:grid-cols-2 gap-4 stagger-enter">
          {extensions.map((ext) => (
            <ExtensionCard key={ext.slug} extension={ext} />
          ))}
        </div>
      </section>
    </div>
  );
}
