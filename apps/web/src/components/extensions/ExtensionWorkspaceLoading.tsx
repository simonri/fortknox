import { PageHeader } from "@fortknox/ui/components/page-header";
import { Skeleton } from "@fortknox/ui/components/skeleton";
import { useQuery } from "@tanstack/react-query";
import { PADDED_CANVAS_CLASS } from "@/components/dashboard/MainContainer";
import InvoiceInboxSkeleton from "@/components/extensions/general/InvoiceInboxSkeleton";
import {
  type ExtensionCatalog,
  extensionCatalogQuery,
  getExtensionDefinition,
} from "@/lib/extensions/catalog";
import { usePathname } from "@/lib/navigation/use-search-params";
import { cn } from "@/lib/utils";

// Mirror of FULLSCREEN_WORKSPACES in ExtensionWorkspaceLoader. The dashboard's
// own fallback has nothing to do with extension workspaces, so this branches
// on the pathname.
const FULLSCREEN_WORKSPACES = new Set(["general/invoice-inbox"]);

/**
 * Port of Accounted's src/app/(dashboard)/e/[sector]/[slug]/loading.tsx. Fortknox: the definitions come from
 * GET /extensions/catalog, so the title is a skeleton until that has been read once.
 */
export function ExtensionWorkspaceLoading() {
  const pathname = usePathname();
  const match = pathname.match(/^\/e\/([^/]+)\/([^/]+)/);
  const sector = match?.[1] ?? "";
  const slug = match?.[2] ?? "";
  const isFullScreen = FULLSCREEN_WORKSPACES.has(`${sector}/${slug}`);
  const catalog = useQuery({
    ...extensionCatalogQuery(),
    enabled: !isFullScreen,
  }).data as ExtensionCatalog | undefined;

  if (isFullScreen) {
    return <InvoiceInboxSkeleton />;
  }

  const definition =
    catalog && sector && slug
      ? getExtensionDefinition(catalog, sector, slug)
      : undefined;
  // ExtensionWorkspaceShell's frame: the top bar, then the workspace's rows.
  return (
    <div className={cn(PADDED_CANVAS_CLASS, "space-y-8")}>
      <PageHeader
        title={definition ? definition.name : <Skeleton className="h-4 w-44" />}
      />
      <div className="space-y-3">
        {[1, 2, 3, 4].map((i) => (
          <Skeleton key={i} className="h-11 w-full" />
        ))}
      </div>
    </div>
  );
}
