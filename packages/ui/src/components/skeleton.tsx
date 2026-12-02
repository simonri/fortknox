import { cn } from "@fortknox/ui/lib/utils";

function Skeleton({
  className,
  ...props
}: React.HTMLAttributes<HTMLDivElement>) {
  return (
    <div
      className={cn("animate-pulse rounded-sm bg-muted", className)}
      {...props}
    />
  );
}

/**
 * Holds its children invisible for the first 300ms, then fades them in: a
 * load that finishes in time never shows a skeleton at all. Ported ahead of
 * web_shell's skeleton delta by tenancy.delta.01 (stubs/tenancy.csv); until
 * that delta brings the animate-late keyframes, the children show at once.
 */
function LateReveal({
  className,
  ...props
}: React.HTMLAttributes<HTMLDivElement>) {
  return (
    <div
      aria-busy="true"
      className={cn("animate-late", className)}
      {...props}
    />
  );
}

export { LateReveal, Skeleton };
