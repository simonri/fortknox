import { ThemeProvider } from "@fortknox/ui/components/theme-provider";
import { TooltipProvider } from "@fortknox/ui/components/tooltip-provider";
import {
  createRootRoute,
  type ErrorComponentProps,
  HeadContent,
  Outlet,
  Scripts,
} from "@tanstack/react-router";
import { Toaster } from "sonner";
import { IntlProvider } from "use-intl";
import { ErrorBoundary } from "@/components/error-boundary";
import { PaletteProvider } from "@/components/providers/PaletteProvider";
import { ScrollbarReveal } from "@/components/ScrollbarReveal";
import { AppErrorBoundary } from "@/components/system/AppErrorBoundary";
import { DeployReloadPrompt } from "@/components/system/DeployReloadPrompt";
import { ThemeColorSync } from "@/components/system/ThemeColorSync";
import { getRequestConfig } from "@/i18n/request";
import { BrandProvider } from "@/lib/branding/brand-context";
import { AuthProvider } from "@/providers/auth";
import { ReactQueryProvider } from "@/providers/react-query";

import appCss from "../styles.css?url";

// Accounted's src/app/layout.tsx. The platform branding (api.companies.branding_config defaults): a branded host's
// name, favicon and font pair come with tenancy's brand context (BrandProvider, tenancy.web.07).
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
  // the root layout.
  loader: () => getRequestConfig(),
  notFoundComponent: () => <p>Page not found</p>,
  // app/error.tsx: everything below the root without a closer boundary (the dashboard has its own).
  errorComponent: AppError,
  head: () => ({
    meta: [
      { charSet: "utf-8" },
      {
        name: "viewport",
        content: "width=device-width, initial-scale=1, viewport-fit=cover",
      },
      { name: "theme-color", content: THEME_COLOR },
      { name: "description", content: APP_DESCRIPTION },
      { name: "apple-mobile-web-app-capable", content: "yes" },
      { name: "apple-mobile-web-app-status-bar-style", content: "default" },
      { name: "apple-mobile-web-app-title", content: APP_NAME },
      { name: "robots", content: "noindex, nofollow" },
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

function RootComponent() {
  const { locale, messages, timeZone } = Route.useLoaderData();
  return (
    <html lang={locale} suppressHydrationWarning>
      <head>
        <HeadContent />
      </head>
      <body className="antialiased">
        <ErrorBoundary>
          {/* timeZone is passed explicitly: every component formats in the zone Accounted's server rendered with. */}
          <IntlProvider locale={locale} messages={messages} timeZone={timeZone}>
            <BrandProvider brand={null}>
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
                        <Outlet />
                        <Toaster richColors closeButton />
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
