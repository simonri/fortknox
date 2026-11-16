import { PageHeader } from "@fortknox/ui/components/page-header";
import { useSuspenseQuery } from "@tanstack/react-query";
import {
  createFileRoute,
  Link,
  notFound,
  useParams,
} from "@tanstack/react-router";
import { useTranslations } from "use-intl";
import ExtensionCard from "@/components/extensions/ExtensionCard";
import {
  type ExtensionCatalog,
  extensionCatalogQuery,
  getSector,
} from "@/lib/extensions/catalog";
import { sectorDescriptionKey, sectorNameKey } from "@/lib/extensions/i18n";
import { resolveIcon } from "@/lib/extensions/icon-resolver";
import type { SectorSlug } from "@/lib/extensions/types";

/** Accounted's src/app/(dashboard)/extensions/[sector]/page.tsx. The sector comes from GET /extensions/catalog. */
export const Route = createFileRoute("/_app/extensions/$sector/")({
  component: SectorExtensionsPage,
});

function SectorExtensionsPage() {
  const { sector: sectorSlug } = useParams({ strict: false }) as {
    sector: string;
  };
  const catalog = useSuspenseQuery(extensionCatalogQuery())
    .data as ExtensionCatalog;
  const sector = getSector(catalog, sectorSlug as SectorSlug);

  const t = useTranslations("extensions");

  if (!sector) throw notFound();

  const nameKey = sectorNameKey(sector.slug);
  const descriptionKey = sectorDescriptionKey(sector.slug);
  const sectorName = nameKey ? t(nameKey) : sector.name;
  const sectorDescription = descriptionKey
    ? t(descriptionKey)
    : sector.description;

  const Icon = resolveIcon(sector.icon);

  return (
    <div>
      <PageHeader title={sectorName} />

      {/* Breadcrumb */}
      <nav className="flex items-center gap-1.5 text-sm text-muted-foreground mb-6">
        <Link
          to="/extensions"
          className="hover:text-foreground transition-colors"
        >
          {t("breadcrumb")}
        </Link>
        <span>/</span>
        <span className="text-foreground">{sectorName}</span>
      </nav>

      {/* Header */}
      <div className="flex items-start gap-4 mb-8">
        <div className="flex h-12 w-12 items-center justify-center rounded-lg bg-secondary flex-shrink-0">
          <Icon className="h-6 w-6 text-foreground" />
        </div>
        <p className="text-sm text-muted-foreground self-center">
          {sectorDescription}
        </p>
      </div>

      {/* Extensions grid */}
      <div className="grid grid-cols-1 md:grid-cols-2 gap-4 stagger-enter">
        {sector.extensions.map((ext) => (
          <ExtensionCard key={ext.slug} extension={ext} />
        ))}
      </div>
    </div>
  );
}
