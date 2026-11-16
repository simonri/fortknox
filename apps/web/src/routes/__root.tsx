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
import { loadHostBrand } from "@/lib/branding/host-brand";
import { AuthProvider } from "@/providers/auth";
import { ReactQueryProvider } from "@/providers/react-query";

import appCss from "../styles.css?url";

// Accounted's src/app/layout.tsx. The platform branding (api.companies.branding_config defaults). The host's brand
// reaches the BrandProvider (BrandWordmark, BrandHomeLink, useBranding()); a branded host's name, favicon and font pair
// in the document head come with tenancy's brand settings (tenancy.web.07).
const APP_NAME = "Fortknox";
const APP_DESCRIPTION = "Ekonomihantering";
const THEME_COLOR = "#ffffff";
const APPLE_TOUCH_ICON_PATH = "/icons/icon-192.png";
const LOGO_PATH = "/favicon.svg";

// next/font's families: the default pair (Geist, Geist Mono) and the Hedvig wordmark serif preload; the curated
// brand font menu (WL-03: Lora, Source Sans 3, Fraunces, Work Sans, Playfair Display, Public Sans) registers its
// @font-face rules on every host, and a browser downloads a menu font only when a branded host resolves its var().
const GOOGLE_FONTS =
  "https://fonts.googleapis.com/css2?family=Geist:wght@100..900&family=Geist+Mono:wght@100..900&family=Hedvig+Letters+Serif&family=Lora:ital,wght@0,400..700;1,400..700&family=Source+Sans+3:ital,wght@0,200..900;1,200..900&family=Fraunces:ital,opsz,wght@0,9..144,100..900;1,9..144,100..900&family=Work+Sans:ital,wght@0,100..900;1,100..900&family=Playfair+Display:ital,wght@0,400..900;1,400..900&family=Public+Sans:ital,wght@0,100..900;1,100..900&display=swap";

export const Route = createRootRoute({
  // The locale (gnubok-locale cookie, written by /user/locale) and its catalog, as next-intl's getRequestConfig gave
  // the root layout, and the host's brand (resolveRequestBrand + toPublicBrand there; null on a default host or a
  // failed read, never an error).
  loader: async () => {
    const [config, brand] = await Promise.all([
      getRequestConfig(),
      loadHostBrand(),
    ]);
    return { ...config, brand };
  },
  // Accounted had no not-found.tsx: Next rendered its built-in 404 inside the root layout. An unmatched URL and a
  // loader's notFound() that no closer route claims both mark this root match _notFound, and TanStack renders this
  // component in the root's Outlet, inside the document and the providers. A notFound() thrown while rendering is
  // caught by AppOutletBoundary below for the same reason.
  notFoundComponent: NotFound,
  // No errorComponent here: TanStack would wrap this route's own component, the document and every provider, in it.
  // app/error.tsx sat inside the root layout, around {children}: that is AppOutletBoundary around the Outlet below.
  head: () => ({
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
      { name: "apple-mobile-web-app-title", content: APP_NAME },
      { title: APP_NAME },
    ],
    links: [
      { rel: "stylesheet", href: appCss },
      { rel: "apple-touch-icon", href: APPLE_TOUCH_ICON_PATH },
      // Always exactly one rel="icon": a branded host's favicon replaces it (tenancy's brand context).
      { rel: "icon", href: LOGO_PATH, type: "image/svg+xml" },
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
    // The push-notification service worker's registration (next/script afterInteractive).
    scripts: [{ src: "/sw-register.js", defer: true }],
  }),

  component: RootComponent,
});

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
 * rendering renders Next's built-in 404 (NotFound) here too. A navigation clears the error,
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
  const { locale, messages, timeZone, brand } = Route.useLoaderData();
  return (
    <html lang={locale} suppressHydrationWarning>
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
