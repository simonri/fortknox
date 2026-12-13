"use client";

// Port of Accounted's src/components/parties/BrandMark.tsx (parties.web.02), ported early by parties.web.01. Fortknox: next-intl is use-intl, fetch('/api/...') goes through apiFetch (the API path minus /api).

import type { ReactNode } from "react";
import { markPortStub } from "@/lib/port-stub";
import { cn } from "@/lib/utils";
import type { VendorKey } from "@/lib/vendor-marks";

/**
 * A counterpart's mark: its initials on a tint derived from the name, so
 * the same counterpart always wears the same colour and no external logo
 * service sees which merchants a company pays. A logo domain, when known,
 * is kept on the row for a later self-hosted logo store.
 */
const HUES = [18, 42, 96, 152, 190, 214, 252, 288, 330];

function hueFor(name: string): number {
  let h = 0;
  for (const ch of name.toLowerCase()) h = (h * 31 + ch.charCodeAt(0)) >>> 0;
  return HUES[h % HUES.length]!;
}

export function initialsFor(name: string): string {
  const words = name
    .replace(/[^\p{L}\p{N} ]+/gu, " ")
    .split(" ")
    .filter(Boolean);
  if (!words.length) return "?";
  if (words.length === 1) return words[0]!.slice(0, 2).toUpperCase();
  return (words[0]![0]! + words[1]![0]!).toUpperCase();
}

export function BrandMark({
  name,
  size = 22,
  className,
  variant,
}: {
  name: string;
  size?: number;
  className?: string;
  /**
   * Stub of the f55bc8614 props (parties.delta.02): the Inkorg's door marks and expected rows pass them; until the
   * delta lands every variant renders the tinted initials. Row: docs/port/manifest/stubs/documents.csv.
   */
  variant?: "initials" | "mark";
  vendor?: VendorKey | null;
  logoUrl?: string | null;
}) {
  if (variant === "mark")
    markPortStub("src/components/parties/BrandMark.tsx:BrandMark variant=mark");
  const hue = hueFor(name);
  return (
    <span
      aria-hidden
      className={cn(
        "inline-flex flex-none items-center justify-center rounded-full font-semibold leading-none tracking-tight",
        className,
      )}
      style={{
        width: size,
        height: size,
        fontSize: Math.round(size * 0.42),
        background: `hsl(${hue} 45% 90%)`,
        color: `hsl(${hue} 45% 28%)`,
      }}
    >
      {initialsFor(name)}
    </span>
  );
}

/**
 * Stub of GlyphMark of Accounted's f55bc8614 BrandMark.tsx (parties.delta.02): the app's own glyph on the quiet chip,
 * for the Inkorg's door marks; the head file's chip, rendered as-is. Row: docs/port/manifest/stubs/documents.csv.
 */
export function GlyphMark({
  size = 22,
  className,
  children,
}: {
  size?: number;
  className?: string;
  children: ReactNode;
}) {
  markPortStub("src/components/parties/BrandMark.tsx:GlyphMark");
  return (
    <span
      aria-hidden
      className={cn(
        "inline-flex flex-none select-none items-center justify-center overflow-hidden rounded-full leading-none",
        "bg-secondary text-foreground",
        className,
      )}
      style={{ width: size, height: size }}
    >
      {children}
    </span>
  );
}
