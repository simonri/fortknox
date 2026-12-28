import type { ReactNode } from "react";
import { cn } from "@/lib/utils";

/**
 * The definition rows of Accounted's src/components/arkiv/DefList.tsx (arkiv.web.01), ported ahead for the import's
 * result step: the label left, the value right and the source at the far edge. Its Section, SourceLink, inlineHref
 * and shortFileName come with arkiv.
 */
export function DefList({
  children,
  className,
}: {
  children: ReactNode;
  className?: string;
}) {
  return <dl className={cn("m-0", className)}>{children}</dl>;
}

export function DefRow({
  label,
  children,
  source,
  muted,
  labelWidth = 150,
}: {
  label: ReactNode;
  children: ReactNode;
  source?: ReactNode;
  muted?: boolean;
  labelWidth?: number;
}) {
  return (
    <div
      className="grid items-baseline gap-x-4 border-b-hairline py-2 last:border-b-0"
      style={{ gridTemplateColumns: `${labelWidth}px minmax(0, 1fr)` }}
    >
      <dt className="text-xs text-muted-foreground">{label}</dt>
      <dd className="m-0 flex items-baseline justify-between gap-3">
        <span
          className={cn(
            "min-w-0 break-words tabular-nums",
            muted && "text-muted-foreground",
          )}
        >
          {children}
        </span>
        {source}
      </dd>
    </div>
  );
}
