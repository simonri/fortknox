import { useBranding } from "@/lib/branding/brand-context";
import { markPortStub } from "@/lib/port-stub";
import { cn } from "@/lib/utils";

/*
 * Stub of Accounted's src/components/branding/BrandWordmark.tsx (tenancy.web.01), for the auth pages (auth.web.01):
 * the text-only wordmark of the default host, the platform's app name. tenancy replaces it with the real component
 * (the branded host's logo).
 */

interface BrandWordmarkProps {
  size?: "hero" | "inline";
  lowercase?: boolean;
  className?: string;
}

export function BrandWordmark({
  size = "hero",
  lowercase = true,
  className,
}: BrandWordmarkProps) {
  markPortStub("src/components/branding/BrandWordmark.tsx:BrandWordmark");
  const branding = useBranding();
  const name = lowercase ? branding.appName.toLowerCase() : branding.appName;

  return (
    <span
      className={cn(
        "font-display tracking-tight inline-block",
        size === "hero" ? "text-5xl md:text-6xl" : "text-base",
        className,
      )}
      style={{ fontWeight: 700 }}
    >
      {name}
    </span>
  );
}
