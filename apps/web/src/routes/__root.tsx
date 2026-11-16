import { TooltipProvider } from "@fortknox/ui/components/tooltip";
import {
  createRootRoute,
  HeadContent,
  Outlet,
  Scripts,
} from "@tanstack/react-router";
import { Toaster } from "sonner";
import { ErrorBoundary } from "@/components/error-boundary";
import { AuthProvider } from "@/providers/auth";
import { ReactQueryProvider } from "@/providers/react-query";

import appCss from "../styles.css?url";

export const Route = createRootRoute({
  notFoundComponent: () => <p>Page not found</p>,
  head: () => ({
    meta: [
      {
        charSet: "utf-8",
      },
      {
        name: "viewport",
        content: "width=device-width, initial-scale=1",
      },
      {
        name: "robots",
        content: "noindex, nofollow",
      },
      {
        title: "Fortknox",
      },
    ],
    links: [
      {
        rel: "stylesheet",
        href: appCss,
      },
      {
        rel: "icon",
        href: "/favicon.svg",
        type: "image/svg+xml",
      },
      {
        rel: "preconnect",
        href: "https://fonts.googleapis.com",
      },
      {
        rel: "preconnect",
        href: "https://fonts.gstatic.com",
        crossOrigin: "anonymous",
      },
      {
        rel: "stylesheet",
        href: "https://fonts.googleapis.com/css2?family=Geist:wght@100..900&family=Geist+Mono:wght@100..900&family=Hedvig+Letters+Serif&display=swap",
      },
      // Accounted's app/manifest.ts, served host-aware by the API (api.web_shell, the edge routes the path there).
      {
        rel: "manifest",
        href: "/manifest.webmanifest",
      },
    ],
  }),

  component: RootComponent,
});

function RootComponent() {
  return (
    <html lang="en" className="dark font-sans">
      <head>
        <HeadContent />
      </head>
      <body className="antialiased">
        <ErrorBoundary>
          <AuthProvider>
            <ReactQueryProvider>
              <TooltipProvider>
                <Outlet />
              </TooltipProvider>
            </ReactQueryProvider>
          </AuthProvider>
        </ErrorBoundary>
        <Toaster theme="dark" richColors closeButton />
        <Scripts />
      </body>
    </html>
  );
}
