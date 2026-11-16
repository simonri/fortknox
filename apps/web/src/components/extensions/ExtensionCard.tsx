import { Card, CardContent } from "@fortknox/ui/components/card";
import { Link } from "@tanstack/react-router";
import { useTranslations } from "use-intl";
import {
  extensionDescriptionKey,
  extensionNameKey,
} from "@/lib/extensions/i18n";
import { resolveIcon } from "@/lib/extensions/icon-resolver";
import type { ExtensionDefinition } from "@/lib/extensions/types";
import CategoryBadge from "./CategoryBadge";

export default function ExtensionCard({
  extension,
}: {
  extension: ExtensionDefinition;
}) {
  const t = useTranslations("extensions");

  const nameKey = extensionNameKey(extension.slug);
  const descriptionKey = extensionDescriptionKey(extension.slug);
  const name = nameKey ? t(nameKey) : extension.name;
  const description = descriptionKey
    ? t(descriptionKey)
    : extension.description;

  const Icon = resolveIcon(extension.icon);

  return (
    <Card className="group relative">
      <CardContent className="p-6">
        <div className="flex items-start gap-3 min-w-0">
          <div className="flex h-10 w-10 items-center justify-center rounded-lg bg-secondary flex-shrink-0">
            <Icon className="h-5 w-5 text-foreground" />
          </div>
          <div className="min-w-0">
            <Link
              to="/extensions/$sector/$extension"
              params={{ sector: extension.sector, extension: extension.slug }}
              className="text-sm font-medium hover:underline"
            >
              {name}
            </Link>
            <p className="text-xs text-muted-foreground mt-0.5 line-clamp-2">
              {description}
            </p>
            <div className="mt-2">
              <CategoryBadge category={extension.category} />
            </div>
          </div>
        </div>
      </CardContent>
    </Card>
  );
}
