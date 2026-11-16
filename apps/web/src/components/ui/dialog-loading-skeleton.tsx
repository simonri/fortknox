"use client";

import {
  Dialog,
  DialogContent,
  DialogTitle,
} from "@fortknox/ui/components/dialog";
import { Skeleton } from "@fortknox/ui/components/skeleton";
import { useTranslations } from "use-intl";

export function DialogLoadingSkeleton() {
  const t = useTranslations("common");

  return (
    <Dialog open>
      <DialogContent className="sm:max-w-2xl">
        <DialogTitle className="sr-only">{t("loading")}</DialogTitle>
        <div className="space-y-4 py-4" role="status">
          <Skeleton className="h-7 w-48" />
          <Skeleton className="h-10 w-full" />
          <Skeleton className="h-10 w-full" />
          <Skeleton className="h-24 w-full" />
        </div>
      </DialogContent>
    </Dialog>
  );
}
