import { ThemeProvider } from "@fortknox/ui/components/theme-provider";
import { TooltipProvider } from "@fortknox/ui/components/tooltip-provider";
import {
  CatchBoundary,
  CatchNotFound,
  createRootRoute,
  type ErrorComponentProps,
  HeadContent,
  isNotFound,
  Outlet,
  Scripts,
  useMatches,
} from "@tanstack/react-router";
import type { CSSProperties } from "react";
import { IntlProvider } from "use-intl";
import { ErrorBoundary } from "@/components/error-boundary";
import { PaletteProvider } from "@/components/providers/PaletteProvider";
import { ScrollbarReveal } from "@/components/ScrollbarReveal";
import { AppErrorBoundary } from "@/components/system/AppErrorBoundary";
import { DeployReloadPrompt } from "@/components/system/DeployReloadPrompt";
import { NotFound } from "@/components/system/NotFound";
import { ThemeColorSync } from "@/components/system/ThemeColorSync";
import { Toaster } from "@/components/ui/toaster";
import { getRequestConfig } from "@/i18n/request";
import { BrandProvider } from "@/lib/branding/brand-context";
import { type HostBrand, loadHostBrand } from "@/lib/branding/host-brand";
import { AuthProvider } from "@/providers/auth";
import { ReactQueryProvider } from "@/providers/react-query";

import appCss from "../styles.css?url";

// Accounted's src/app/layout.tsx. The platform branding (api.companies.branding_config defaults). The host's brand
// (GET /brand) reaches the BrandProvider (BrandWordmark, BrandHomeLink, useBranding()) and the document head: the
// title and apple-mobile-web-app-title (generateMetadata's brand.appName ?? getBranding().appName), the one rel=icon
// (brand.faviconUrl ?? brand.logoUrl ?? branding.logoPath) and the <html> font pair style.
const APP_NAME = "Fortknox";
const APP_DESCRIPTION = "Ekonomihantering";
const THEME_COLOR = "#ffffff";
const APPLE_TOUCH_ICON_PATH = "/icons/icon-192.png";
const LOGO_PATH = "/favicon.svg";

// next/font's families: the default pair (Inter, Geist Mono; Stil v3, product decision 2026-10-29: Inter is the one
// face for text, Geist Mono stays for account numbers and code, Hedvig for headline numbers) and the Hedvig wordmark
// serif preload; the curated brand font menu (WL-03: Lora, Source Sans 3, Fraunces, Work Sans, Playfair Display,
// Public Sans) registers its @font-face rules on every host, and a browser downloads a menu font only when a branded
// host resolves its var().
const GOOGLE_FONTS =
  "https://fonts.googleapis.com/css2?family=Inter:wght@100..900&family=Geist+Mono:wght@100..900&family=Hedvig+Letters+Serif&family=Lora:ital,wght@0,400..700;1,400..700&family=Source+Sans+3:ital,wght@0,200..900;1,200..900&family=Fraunces:ital,opsz,wght@0,9..144,100..900;1,9..144,100..900&family=Work+Sans:ital,wght@0,100..900;1,100..900&family=Playfair+Display:ital,wght@0,400..900;1,400..900&family=Public+Sans:ital,wght@0,100..900;1,100..900&display=swap";

export const Route = createRootRoute({
  // The locale (gnubok-locale cookie, written by /user/locale) and its catalog, as next-intl's getRequestConfig gave
  // the root layout, and the host's brand (resolveRequestBrand + toPublicBrand there; null on a default host or a
  // failed read, never an error).
  loader: async () => {
    const [config, host] = await Promise.all([
      getRequestConfig(),
      loadHostBrand(),
    ]);
    return { ...config, ...host };
  },
  // Accounted's app/not-found.tsx, which Next rendered inside the root layout. An unmatched URL and a loader's
  // notFound() that no closer route claims both mark this root match _notFound, and TanStack renders this component
  // in the root's Outlet, inside the document and the providers. A notFound() thrown while rendering is caught by
  // AppOutletBoundary below for the same reason (inside the dashboard, DashboardPageBoundary catches it first).
  notFoundComponent: NotFound,
  // No errorComponent here: TanStack would wrap this route's own component, the document and every provider, in it.
  // app/error.tsx sat inside the root layout, around {children}: that is AppOutletBoundary around the Outlet below.
  head: ({ loaderData }) => {
    const appName = brandAppName(loaderData?.brand ?? null);
    return {
      meta: [
        { charSet: "utf-8" },
        {
          name: "viewport",
          content: "width=device-width, initial-scale=1, viewport-fit=cover",
        },
        { name: "theme-color", content: THEME_COLOR },
        { name: "description", content: APP_DESCRIPTION },
        // Next 16 renders appleWebApp.capable as the unprefixed tag.
        { name: "mobile-web-app-capable", content: "yes" },
        { name: "apple-mobile-web-app-status-bar-style", content: "default" },
        { name: "apple-mobile-web-app-title", content: appName },
        { title: appName },
      ],
      links: [
        { rel: "stylesheet", href: appCss },
        { rel: "apple-touch-icon", href: APPLE_TOUCH_ICON_PATH },
        // Always exactly one rel="icon": the brand's square favicon when set, else its logo, else the default mark.
        iconLink(loaderData ?? null),
        { rel: "preconnect", href: "https://fonts.googleapis.com" },
        {
          rel: "preconnect",
          href: "https://fonts.gstatic.com",
          crossOrigin: "anonymous",
        },
        { rel: "stylesheet", href: GOOGLE_FONTS },
        // Accounted's app/manifest.ts, served host-aware by the API (api.web_shell, the edge routes the path there).
        { rel: "manifest", href: "/manifest.webmanifest" },
      ],
      // The service worker's registration (next/script afterInteractive), which keeps the app installable.
      scripts: [{ src: "/sw-register.js", defer: true }],
    };
  },

  component: RootComponent,
});

/** generateMetadata's title and appleWebApp.title: the host brand's app name, else the platform's. */
export function brandAppName(brand: HostBrand["brand"]): string {
  return brand?.appName ?? APP_NAME;
}

/**
 * layout.tsx's tab icon: `brand?.faviconUrl ?? brand?.logoUrl ?? branding.logoPath`. Only the default mark is known
 * to be an SVG; a brand's upload is served with its own type, so its link names none (as Accounted's did not).
 */
export function iconLink(
  host: Pick<HostBrand, "brand" | "faviconUrl"> | null,
): {
  rel: "icon";
  href: string;
  type?: string;
} {
  const href = host?.faviconUrl ?? host?.brand?.logoUrl ?? null;
  return href === null
    ? { rel: "icon", href: LOGO_PATH, type: "image/svg+xml" }
    : { rel: "icon", href };
}

/**
 * The <html> style of the curated font menu (WL-03): --font-display/--font-body from getBrandFontPair(brand.fontKey).
 * Null (no brand, the default pair or an unknown key) is no style attribute at all, so default hosts stay as before.
 */
export function fontPairStyle(
  fontPair: HostBrand["fontPair"],
): CSSProperties | undefined {
  return fontPair
    ? ({
        "--font-display": fontPair.display,
        "--font-body": fontPair.body,
      } as CSSProperties)
    : undefined;
}

function AppError({ error }: ErrorComponentProps) {
  return (
    <AppErrorBoundary
      error={error instanceof Error ? error : new Error(String(error))}
      scope="app"
    />
  );
}

/**
 * Accounted's app/error.tsx, where Next put it: inside the root layout, around {children}. A render error of any page
 * or layout without a closer boundary (the _app shell itself, login, onboarding, select-company) renders AppError
 * here, so the document, the stylesheets, the providers and the toaster stay mounted. A notFound() thrown while
 * rendering renders app/not-found.tsx (NotFound) here too. A navigation clears the error,
 * keyed on the presented leaf match as DashboardPageBoundary is. The providers' own failures reach ErrorBoundary
 * (GlobalError, app/global-error.tsx) outside them.
 */
function AppOutletBoundary() {
  const page = useMatches({ select: (matches) => matches.at(-1)?.id });
  return (
    <CatchBoundary
      getResetKey={() => page ?? ""}
      errorComponent={AppError}
      onCatch={(error) => {
        // A notFound() belongs to the router's not-found handling, as in TanStack's own route boundary.
        if (isNotFound(error)) throw error;
      }}
    >
      {/* Without this, a render-time notFound() reaches the root match's own CatchNotFound, which wraps this route's
          component, and the 404 would replace the document. */}
      <CatchNotFound fallback={() => <NotFound />}>
        <Outlet />
      </CatchNotFound>
    </CatchBoundary>
  );
}

function RootComponent() {
  const { locale, messages, timeZone, brand, fontPair } = Route.useLoaderData();
  return (
    <html
      lang={locale}
      suppressHydrationWarning
      style={fontPairStyle(fontPair)}
    >
      <head>
        <HeadContent />
      </head>
      <body className="antialiased">
        <ErrorBoundary>
          {/* timeZone is passed explicitly: every component formats in the zone Accounted's server rendered with. */}
          <IntlProvider locale={locale} messages={messages} timeZone={timeZone}>
            <BrandProvider brand={brand}>
              <ThemeProvider
                attribute="class"
                defaultTheme="light"
                enableSystem
                disableTransitionOnChange
              >
                <PaletteProvider>
                  <AuthProvider>
                    <ReactQueryProvider>
                      <TooltipProvider>
                        <AppOutletBoundary />
                        <Toaster />
                        <DeployReloadPrompt />
                        <ThemeColorSync />
                        <ScrollbarReveal />
                      </TooltipProvider>
                    </ReactQueryProvider>
                  </AuthProvider>
                </PaletteProvider>
              </ThemeProvider>
            </BrandProvider>
          </IntlProvider>
        </ErrorBoundary>
        <Scripts />
      </body>
    </html>
  );
}
