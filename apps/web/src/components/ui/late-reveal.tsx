import { cn } from "@fortknox/ui/lib/utils";
import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of LateReveal from Accounted's src/components/ui/skeleton.tsx (web_shell.web.02, whose port is
 * packages/ui/src/components/skeleton.tsx) with its TS body, for the migration wizard's loading rows. It marks itself
 * (markPortStub); web_shell brings the skeleton file to the pin, exports LateReveal from @fortknox/ui and deletes this
 * file. The animate-late utility comes with that delta; until then the rows show without the 300ms hold.
 */
export function LateReveal({
  className,
  ...props
}: React.HTMLAttributes<HTMLDivElement>) {
  markPortStub("src/components/ui/skeleton.tsx:LateReveal");
  return (
    <div
      aria-busy="true"
      className={cn("animate-late", className)}
      {...props}
    />
  );
}
