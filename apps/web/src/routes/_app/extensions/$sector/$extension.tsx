import { Button } from "@fortknox/ui/components/button";
import { PageHeader } from "@fortknox/ui/components/page-header";
import { useSuspenseQuery } from "@tanstack/react-query";
import {
  createFileRoute,
  Link,
  notFound,
  useParams,
} from "@tanstack/react-router";
import { useTranslations } from "use-intl";
import CategoryBadge from "@/components/extensions/CategoryBadge";
import {
  hasWorkspace as catalogHasWorkspace,
  type ExtensionCatalog,
  extensionCatalogQuery,
  getExtensionDefinition,
  getSector,
} from "@/lib/extensions/catalog";
import {
  extensionDescriptionKey,
  extensionLongDescriptionKey,
  extensionNameKey,
  sectorNameKey,
} from "@/lib/extensions/i18n";
import { resolveIcon } from "@/lib/extensions/icon-resolver";
import type { SectorSlug } from "@/lib/extensions/types";

/**
 * Accounted's src/app/(dashboard)/extensions/[sector]/[extension]/page.tsx. The definition, whether it has a
 * workspace (WORKSPACES' keys) and the request's app name come from GET /extensions/catalog.
 */
export const Route = createFileRoute("/_app/extensions/$sector/$extension")({
  component: ExtensionDetailPage,
});

function ExtensionDetailPage() {
  const { sector: sectorSlug, extension: extensionSlug } = useParams({
    strict: false,
  }) as { sector: string; extension: string };
  const catalog = useSuspenseQuery(extensionCatalogQuery())
    .data as ExtensionCatalog;

  const t = useTranslations("extensions");

  const definition = getExtensionDefinition(catalog, sectorSlug, extensionSlug);
  if (!definition) throw notFound();

  const sector = getSector(catalog, sectorSlug as SectorSlug);

  // Some long descriptions carry the {appName} ICU parameter (WL-12 appName
  // sweep); passing it unconditionally is harmless for messages without it.
  const appName = catalog.appName;

  const nameKey = extensionNameKey(definition.slug);
  const descriptionKey = extensionDescriptionKey(definition.slug);
  const longDescriptionKey = extensionLongDescriptionKey(definition.slug);
  const extensionName = nameKey ? t(nameKey) : definition.name;
  const extensionDescription = descriptionKey
    ? t(descriptionKey, { appName })
    : definition.description;
  const extensionLongDescription = longDescriptionKey
    ? t(longDescriptionKey, { appName })
    : definition.longDescription;

  const sectorLabel = (() => {
    if (!sector) return sectorSlug;
    const key = sectorNameKey(sector.slug);
    return key ? t(key) : sector.name;
  })();

  const Icon = resolveIcon(definition.icon);

  const hasWorkspace = catalogHasWorkspace(catalog, sectorSlug, extensionSlug);
  // /e/$sector/$slug is the workspace module's route; typed as a plain string until it is in the route tree.
  const workspaceHref: string = `/e/${sectorSlug}/${extensionSlug}`;

  const dataPatternLabels: Record<string, string> = {
    core: t("data_pattern_core"),
    manual: t("data_pattern_manual"),
    both: t("data_pattern_both"),
  };

  return (
    <div>
      <PageHeader
        title={extensionName}
        action={
          hasWorkspace ? (
            <Button size="sm" asChild>
              <Link to={workspaceHref}>{t("open")}</Link>
            </Button>
          ) : undefined
        }
      />

      {/* Breadcrumb */}
      <nav className="flex items-center gap-1.5 text-sm text-muted-foreground mb-6">
        <Link
          to="/extensions"
          className="hover:text-foreground transition-colors"
        >
          {t("breadcrumb")}
        </Link>
        <span>/</span>
        <Link
          to="/extensions/$sector"
          params={{ sector: sectorSlug }}
          className="hover:text-foreground transition-colors"
        >
          {sectorLabel}
        </Link>
        <span>/</span>
        <span className="text-foreground">{extensionName}</span>
      </nav>

      {/* Header */}
      <div className="flex items-start gap-4 mb-8">
        <div className="flex h-12 w-12 items-center justify-center rounded-lg bg-secondary flex-shrink-0">
          <Icon className="h-6 w-6 text-foreground" />
        </div>
        <div>
          <p className="text-sm text-muted-foreground">
            {extensionDescription}
          </p>
          <div className="mt-2">
            <CategoryBadge category={definition.category} />
          </div>
        </div>
      </div>

      {/* Details */}
      <div className="space-y-6">
        <div>
          <h2 className="text-sm uppercase tracking-wider text-muted-foreground mb-2">
            {t("description_heading")}
          </h2>
          <p className="text-sm text-muted-foreground leading-relaxed">
            {extensionLongDescription}
          </p>
        </div>

        <div>
          <h2 className="text-sm uppercase tracking-wider text-muted-foreground mb-2">
            {t("data_source_heading")}
          </h2>
          <p className="text-sm text-muted-foreground">
            {dataPatternLabels[definition.dataPattern]}
          </p>
          {definition.readsCoreTables &&
            definition.readsCoreTables.length > 0 && (
              <p className="text-xs text-muted-foreground mt-1">
                {t("reads_from", {
                  tables: definition.readsCoreTables.join(", "),
                })}
              </p>
            )}
        </div>
      </div>
    </div>
  );
}
